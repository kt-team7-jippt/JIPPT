"""지역 지도에 쓸 경계 자료를 준비합니다."""
from __future__ import annotations
import json
from collections import defaultdict
from pathlib import Path
API_REGIONS = {
    "11": "서울특별시",
    "12": "전남광주통합특별시",
    "26": "부산광역시",
    "27": "대구광역시",
    "28": "인천광역시",
    "30": "대전광역시",
    "31": "울산광역시",
    "36": "세종특별자치시",
    "41": "경기도",
    "43": "충청북도",
    "44": "충청남도",
    "47": "경상북도",
    "48": "경상남도",
    "50": "제주특별자치도",
    "51": "강원특별자치도",
    "52": "전북특별자치도",
}
BOUNDARY_VERSION = "20261001"
BOUNDARY_URL = (
    "https://raw.githubusercontent.com/vuski/admdongkor/"
    f"master/ver{BOUNDARY_VERSION}/HangJeongDong_ver{BOUNDARY_VERSION}.geojson"
)

# 시·도 지도 경계 자료 다운로드 및 검증
def prepare_province_geometry(path: str | Path = "province_geometry.json") -> dict:
    import requests
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union
    response = requests.get(BOUNDARY_URL, timeout=120)
    response.raise_for_status()
    source = response.json()
    if source.get("type") != "FeatureCollection" or not source.get("features"):
        raise ValueError("행정구역 경계 데이터가 GeoJSON FeatureCollection 형식이 아닙니다.")
    grouped = defaultdict(list)
    for feature in source["features"]:
        props = feature.get("properties", {})
        code = str(props.get("sido", "")).strip()
        name = str(props.get("sidonm", "")).strip()
        if code not in API_REGIONS or name != API_REGIONS[code]:
            raise ValueError(f"API 지역 코드와 지도 지역명이 맞지 않습니다: {code} / {name}")
        geom = shape(feature["geometry"])
        if geom.is_empty or not geom.is_valid or geom.geom_type not in {"Polygon", "MultiPolygon"}:
            raise ValueError(f"사용할 수 없는 지도 경계입니다: {name}")
        grouped[code].append(geom)
    if set(grouped) != set(API_REGIONS):
        raise ValueError(f"지도 경계가 없는 시도 코드: {sorted(set(API_REGIONS)-set(grouped))}")
    features = []
    bounds = []
    for code, name in API_REGIONS.items():
        merged = unary_union(grouped[code])
        if merged.is_empty or not merged.is_valid:
            raise ValueError(f"시도 경계 결합 결과를 확인해야 합니다: {name}")
        features.append(
            {
                "type": "Feature",
                "properties": {"api_code": code, "api_name": name},
                "geometry": mapping(merged),
            }
        )
        bounds.append(merged.bounds)
    result = {
        "type": "FeatureCollection",
        "bbox": [
            min(x[0] for x in bounds),
            min(x[1] for x in bounds),
            max(x[2] for x in bounds),
            max(x[3] for x in bounds),
        ],
        "metadata": {
            "boundary_version": BOUNDARY_VERSION,
            "source": "https://github.com/vuski/admdongkor",
            "license": "CC BY 4.0",
        },
        "features": features,
    }
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".pending")
    temporary.write_text(
        json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    temporary.replace(output)
    return result

# 저장된 시·도 경계 자료 읽기
def load_province_geometry(path: str | Path = "province_geometry.json") -> dict | None:
    file = Path(path)
    if not file.is_file():
        return None
    try:
        value = json.loads(file.read_text(encoding="utf-8"))
        if value.get("type") == "FeatureCollection" and len(value.get("features", [])) == len(
            API_REGIONS
        ):
            return value
    except (OSError, ValueError, TypeError):
        return None
    return None

# 좌표가 지도 경계선 안에 있는지 확인
def inside_ring(lon, lat, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > lat) != (yj > lat)) and lon < (xj - xi) * (lat - yi) / (
            yj - yi + 1e-15
        ) + xi:
            inside = not inside
        j = i
    return inside

# 지도 도형에 좌표가 포함되는지 계산
def geometry_contains(shape, lon, lat):
    if shape["type"] == "Polygon":
        polygons = [shape["coordinates"]]
    elif shape["type"] == "MultiPolygon":
        polygons = shape["coordinates"]
    else:
        return False
    for polygon in polygons:
        if (
            polygon
            and inside_ring(lon, lat, polygon[0])
            and not any(inside_ring(lon, lat, hole) for hole in polygon[1:])
        ):
            return True
    return False

def display_map_features(geometry):
    """Presentation only: omit eastern offshore polygons from this notice selector.
    Keep the underlying administrative dataset and district filtering untouched.
    Projection is consistent for all regions; each SVG path carries its API code.
    """
    import math
    from copy import deepcopy
    features = deepcopy(geometry["features"])
    polygons = []
    for feature in features:
        geom = feature["geometry"]
        parts = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
        # In the bundled boundary, Ulleungdo/Dokdo are the eastern offshore
        # Gyeongbuk polygons, all east of 130 degrees. Never change source data.
        if feature["properties"]["api_code"] == "47":
            parts = [p for p in parts if min(x[0] for x in p[0]) < 130]
        polygons.append((feature["properties"],parts))
    def project(x,y):
        return x, -math.degrees(math.log(math.tan(math.pi/4+math.radians(y)/2)))
    points = [project(*xy[:2]) for _,parts in polygons for p in parts for r in p for xy in r]
    xmin,ymin=min(x[0] for x in points),min(x[1] for x in points)
    xmax,ymax=max(x[0] for x in points),max(x[1] for x in points)
    scale= min(570/(xmax-xmin),460/(ymax-ymin))
    def path(ring):
        coords=[project(*xy[:2]) for xy in ring]
        return "M"+" L".join(f"{(x-xmin)*scale+(600-(xmax-xmin)*scale)/2:.2f},{(y-ymin)*scale+15:.2f}" for x,y in coords)+" Z"
    return [{"code":str(props["api_code"]),"name":props["api_name"],
             "path":" ".join(path(ring) for p in parts for ring in p)} for props,parts in polygons]

def apply_map_event(state,event,labels):
    """Apply a fresh click before constructing the selectbox; ignore replayed events."""
    if not isinstance(event,dict) or not event.get("event_id") or event.get("event_id")==state.get("jippt_map_event"):
        return False
    state["jippt_map_event"]=event["event_id"]
    code=str(event.get("code",""))
    if code not in labels or code==state.get("selected_map_region"):
        return False
    state["selected_map_region"]=code
    state["jippt_region"]=labels[code]
    state.pop("jippt_district",None)
    state.pop("jippt_search",None)
    return True
