import logging
import math
import requests
from datetime import datetime, timedelta, timezone
from io import BytesIO
from PIL import Image
from typing import NamedTuple
from .const import BASE, BASE_NC

_LOGGER = logging.getLogger(__name__)

COLOR_DICT_WM = {
    (255, 170, 0): "sunny",
    (170, 170, 170): "cloudy",
    (0, 65, 255): "rainy",
    (160, 210, 255): "snowy-rainy",
    (242, 242, 255): "snowy",
}
COLOR_DICT_R3 = {
    (160, 210, 255): 1,
    (33, 140, 255): 3,
    (0, 65, 255): 5,
    (255, 245, 0): 7,
    (255, 153, 0): 10,
}
COLOR_DICT_S3 = {
    (160, 210, 255): 1,
    (33, 140, 255): 2,
    (0, 65, 255): 3,
}
COLOR_DICT_NC = {
    (242, 242, 255): 1,
    (160, 210, 255): 5,
    (33, 140, 255): 10,
    (0, 65, 255): 20,
    (255, 245, 0): 30,
    (255, 153, 0): 50,
    (255, 40, 0): 80,
    (180, 0, 104): 100,
}
COLOR_DICT_LNC = {
    (200, 0, 255): 4,
    (255, 40, 0): 3,
    (255, 170, 0): 2,
    (255, 245, 0): 1,
}
COLOR_DICT_GNC = {
    (255, 40, 0): 2,
    (250, 245, 0): 1,
}


class NcConfig(NamedTuple):
    num: int
    element: str
    zoom: int
    color: dict


NOWCAST_CONFIG = {
    "rain":    NcConfig(2, "hrpns", 8, COLOR_DICT_NC),
    "thunder": NcConfig(3, "thns", 8, COLOR_DICT_LNC),
    "tornado": NcConfig(3, "trns", 8, COLOR_DICT_GNC),
}


def parse_time(s):
    # "20261110090000" → UTC
    return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def get_target_times():
    res = requests.get(f"{BASE}/targetTimes.json", timeout=10)
    res.raise_for_status()
    return res.json()


# ---- temperature(geojson) ----
def get_temp_geojson(basetime, validtime, element="temp_point"):
    url = f"{BASE}/{basetime}/none/{validtime}/surf/{element}/data.geojson"
    res = requests.get(url, params={"id": element}, timeout=30)
    res.raise_for_status()
    return res.json()


def get_first_minmax(times, lat, lon):
    result = {}
    # validtimeの古い順に並べて、最初に見つかったものを使う
    for t in sorted(times, key=lambda t: t["validtime"]):
        for key, element in (("min_temp", "min_temp_point"), ("max_temp", "max_temp_point")):
            if key not in result and element in t["elements"]:  # まだ取っていなくて、値があるとき
                geo = get_temp_geojson(t["basetime"], t["validtime"], element)
                result[key] = nearest_temp(geo, lat, lon, element)
    return result


_nearest_idx = {}


def nearest_temp(geojson, lat, lon, element="temp_point"):
    features = geojson["features"]
    key = (lat, lon, element)

    # 覚えている番号があれば、全地点を調べずにそこだけ見る
    cached = _nearest_idx.get(key)
    if cached is not None:
        i, coord = cached
        # 同じ番号の地点が、同じ座標のままか確認する(地点の並びが変わっていないか)
        if i < len(features) and features[i]["geometry"]["coordinates"] == coord:
            return int(features[i]["properties"]["value"])

    # 初回、または並びが変わっていたときだけ全地点を調べる
    best_i = None
    best_dist = None
    for i, f in enumerate(features):
        x, y = f["geometry"]["coordinates"]
        dist = (x - lon) ** 2 + (y - lat) ** 2
        if best_dist is None or dist < best_dist:
            best_dist = dist
            best_i = i

    _nearest_idx[key] = (best_i, features[best_i]["geometry"]["coordinates"])
    return int(features[best_i]["properties"]["value"])


# ---- weather(PNG tile) ----
def latlon_to_tile(lat, lon, z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return int(x), int(y), x - int(x), y - int(y)  # タイル番号と、タイル内の位置(0〜1)


def get_pixel(basetime, validtime, element, lat, lon, z=8, base=BASE):
    tx, ty, fx, fy = latlon_to_tile(lat, lon, z)
    url = f"{base}/{basetime}/none/{validtime}/surf/{element}/{z}/{tx}/{ty}.png"
    res = requests.get(url, timeout=10)
    res.raise_for_status()
    img = Image.open(BytesIO(res.content)).convert("RGBA")
    return img.getpixel((int(fx * img.width), int(fy * img.height)))


def color_to_value(rgba, color_dict, default=None):
    r, g, b, a = rgba
    if a == 0:
        return default  # 透明のとき
    nearest = min(
        color_dict,
        key=lambda c: (c[0] - r) ** 2 + (c[1] - g) ** 2 + (c[2] - b) ** 2,
    )
    return color_dict[nearest]


# ---- まとめ ----
_cache = {}  # {(緯度, 経度, target): (前回のtargetTimes, 前回の予報)}


def get_forecast(lat, lon):
    times = get_target_times()
    basetime = times[0]["basetime"]
    cached = _cache.get((lat, lon))
    if cached is not None and cached[0] == basetime:
        return cached[1]  # targetTimesが同じなら、前回の予報をそのまま返す

    forecast = []
    sorted_times = sorted(times, key=lambda t: t["validtime"])  # 古い順
    for i, t in enumerate(sorted_times):
        if "temp_point" not in t["elements"]:
            continue
        # 次の予報時刻のwmがない(最後の1件など)ものは、天気が決まらないので飛ばす
        if i + 1 >= len(sorted_times) or "wm" not in sorted_times[i + 1]["elements"]:
            continue

        nxt = sorted_times[i + 1]
        args = (nxt["basetime"], nxt["validtime"])
        rain = color_to_value(get_pixel(*args, "r3", lat, lon), COLOR_DICT_R3, default=0)
        condition = color_to_value(get_pixel(*args, "wm", lat, lon), COLOR_DICT_WM)
        # snow = color_to_value(get_pixel(*args, "s3", lat, lon), COLOR_DICT_S3, default=0)
        geo = get_temp_geojson(t["basetime"], t["validtime"])
        forecast.append({
            "datetime": parse_time(t["validtime"]).isoformat(),
            "condition": condition,
            "temperature": nearest_temp(geo, lat, lon),
            "precipitation": rain,
            # "snowfall": snow,
        })

    forecast.sort(key=lambda f: f["datetime"])
    result = {"hourly": forecast, "min_temp": None, "max_temp": None}
    result.update(get_first_minmax(times, lat, lon))  # 値があれば上書きする
    _cache[(lat, lon)] = (basetime, result)
    return result


# ---- ナウキャストJSON ----
def get_nc_times(num=2):
    res = requests.get(f"{BASE_NC}/targetTimes_N{num}.json", timeout=10)
    res.raise_for_status()
    return res.json()


_cache_nc = {}  # {(緯度, 経度, 種類): (前回のtimes, 前回の合計)}


def get_nowcast(lat, lon, trg="rain"):
    cfg = NOWCAST_CONFIG.get(trg)
    if cfg is None:
        raise ValueError(f"未対応のtrg: {trg}")

    times = get_nc_times(cfg.num)
    basetime = times[0]["basetime"]
    cached = _cache_nc.get((lat, lon, trg))
    if cached is not None and cached[0] == basetime:
        return cached[1]

    nowcast = []
    for t in times:
        if cfg.element not in t["elements"]:
            continue
        if t["basetime"] != basetime:
            continue
        pixel = get_pixel(
            t["basetime"], t["validtime"], cfg.element, lat, lon, z=cfg.zoom, base=BASE_NC
        )
        nowcast.append({
            "basetime": t["basetime"],
            "datetime": parse_time(t["validtime"]).isoformat(),
            trg: color_to_value(pixel, cfg.color, default=0)
        })

    nowcast.sort(key=lambda n: n["datetime"])  # 時刻の古い順

    _cache_nc[(lat, lon, trg)] = (basetime, nowcast)
    return nowcast


def get_nowcast_now(lat, lon, trg, nowcast):
    if not nowcast:
        return None
    cfg = NOWCAST_CONFIG.get(trg)
    basetime = nowcast[0]["basetime"]
    measured = get_pixel(basetime, basetime, cfg.element, lat, lon, z=cfg.zoom, base=BASE_NC)
    return color_to_value(measured, cfg.color, default=0)


def get_rain_next_hour(lat, lon):
    trg = "rain"
    nowcast = get_nowcast(lat, lon, trg)
    return round(sum(n[trg] for n in nowcast) * 5 / 60, 1)


def nc_threshold_to_value(stage):
    """段階(1〜8)を、COLOR_DICT_NCの何番目かとして値(mm/h)に変換する"""
    return list(COLOR_DICT_NC.values())[stage - 1]


def already_raining(lat, lon, nowcast):
    if not nowcast:
        return False
    nc_now = get_nowcast_now(lat, lon, "rain", nowcast)
    if not nc_now:
        return False
    return nc_now >= 0


if __name__ == "__main__":
    for item in get_forecast(35.68, 139.77)["hourly"]:
        print(item)
        print(get_rain_next_hour(35.68, 139.77)) 