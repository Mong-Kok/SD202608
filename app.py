import os
import io
import sys
import uuid  # 表示用の一時ファイル保存でユニークIDを生成するためにインポート
import requests  # 外部API通信用（Wikidata, OpenStreetMap等）にインポートを追加
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify
from urllib.parse import quote  # quoteモジュールをインポート
from PIL import Image, ImageOps
from PIL.ExifTags import TAGS, GPSTAGS
import exifread
import markdown
from google import genai
from google.genai import types
import math

app = Flask(__name__)
app.secret_key = os.urandom(24)

# 一時ファイル保存用の設定
UPLOAD_FOLDER = os.path.join('static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

# OSMのwikipediaタグから正しい多言語URLを作成する安全なコンバーター
def osm_wikipedia_to_url(wikipedia_tag):
    if not wikipedia_tag or ':' not in wikipedia_tag:
        return None

    lang, title = wikipedia_tag.split(':', 1)
    lang = lang.strip()
    title = title.strip().replace(' ', '_')

    if not lang or not title:
        return None

    return f"https://{lang}.wikipedia.org/wiki/{quote(title)}"

# 同一名称の重複誤マージを防ぐための、名前類似＋距離AND条件判定（30m以内）
def is_same_place_by_name_and_distance(name_a, lat_a, lon_a, name_b, lat_b, lon_b, max_dist_m=30):
    if not name_a or not name_b:
        return False

    name_a_clean = name_a.strip()
    name_b_clean = name_b.strip()

    name_match = (
        name_a_clean == name_b_clean or
        name_a_clean in name_b_clean or
        name_b_clean in name_a_clean
    )

    if not name_match:
        return False

    # 距離の計算
    dist, _ = calculate_distance_and_bearing(float(lat_a), float(lon_a), float(lat_b), float(lon_b))
    return dist <= max_dist_m

def convert_dms_to_decimal(dms, ref):
    """
    度分秒（DMS）のリストを十進法（Decimal Degrees）の浮動小数点数に変換する
    """
    try:
        if not dms or len(dms) < 3:
            return None
        degrees = dms[0]
        minutes = dms[1] / 60.0
        seconds = dms[2] / 3600.0
        decimal = degrees + minutes + seconds
        if ref in ['S', 'W']:
            decimal = -decimal
        return decimal
    except Exception as e:
        print(f"[Exifパースエラー] DMS変換中にエラーが発生しました: {e}", file=sys.stderr)
        return None

def extract_exif_data(image_bytes):
    """
    Pillowとexifreadを使用して、必要なExifデータを相補的に高精度抽出する
    """
    # 抽出ターゲットの初期化（未検出はNone）
    exif_data = {
        'GPSLatitudeRef': None,
        'GPSLatitude': None,
        'GPSLongitudeRef': None,
        'GPSLongitude': None,
        'GPSAltitude': None,
        'GPSTimeStamp': None,
        'GPSSpeedRef': None,
        'GPSSpeed': None,
        'GPSImgDirectionRef': None,
        'GPSImgDirection': None,
        'GPSDateStamp': None,
        'GPSHPositioningError': None,
        'FocalLengthIn35mmFormat': None,
        'AccelerationVector': None,
        'Orientation': None
    }

    # 1. exifread による解析
    try:
        f = io.BytesIO(image_bytes)
        tags = exifread.process_file(f, details=True)
    except Exception as e:
        print(f"[Exifパース警告] exifreadでの解析に失敗しました: {e}", file=sys.stderr)
        tags = {}

    # 2. Pillow による解析（フォールバック用）
    try:
        img = Image.open(io.BytesIO(image_bytes))
        pil_exif = img.getexif()
    except Exception as e:
        print(f"[Exifパース警告] Pillowでの画像オープンに失敗しました: {e}", file=sys.stderr)
        pil_exif = None

    pil_tags = {}
    if pil_exif:
        for tag_id, val in pil_exif.items():
            tag_name = TAGS.get(tag_id, tag_id)
            pil_tags[tag_name] = val
        # GPS Info IFD (0x8825) の取得
        try:
            gps_info = pil_exif.get_ifd(0x8825)
            if gps_info:
                for gps_tag_id, val in gps_info.items():
                    gps_tag_name = GPSTAGS.get(gps_tag_id, gps_tag_id)
                    pil_tags[gps_tag_name] = val
        except Exception as e:
            print(f"[Exifパース警告] Pillow GPS IFDの取得に失敗しました: {e}", file=sys.stderr)

    # exifreadとPillowから最適な値を探索して取得するヘルパー
    def find_val(exifread_keys, pil_keys):
        if isinstance(exifread_keys, str):
            exifread_keys = [exifread_keys]
        if isinstance(pil_keys, str):
            pil_keys = [pil_keys]
            
        for ek in exifread_keys:
            if ek in tags:
                return tags[ek]
        for pk in pil_keys:
            if pk in pil_tags:
                return pil_tags[pk]
        return None

    # 各項目を抽出
    exif_data['GPSLatitudeRef'] = find_val('GPS GPSLatitudeRef', 'GPSLatitudeRef')
    exif_data['GPSLongitudeRef'] = find_val('GPS GPSLongitudeRef', 'GPSLongitudeRef')
    
    raw_lat = find_val('GPS GPSLatitude', 'GPSLatitude')
    raw_lon = find_val('GPS GPSLongitude', 'GPSLongitude')

    # DMS形式のパース
    def parse_dms_values(raw_val):
        if raw_val is None:
            return None
        if hasattr(raw_val, 'values'):
            vals = raw_val.values
        else:
            vals = raw_val
            
        if isinstance(vals, (list, tuple)):
            converted = []
            for v in vals:
                try:
                    converted.append(float(v.num) / float(v.den))
                except AttributeError:
                    if isinstance(v, (tuple, list)) and len(v) == 2:
                        converted.append(float(v[0]) / float(v[1]))
                    else:
                        converted.append(float(v))
            return converted
        return None

    parsed_lat = parse_dms_values(raw_lat)
    parsed_lon = parse_dms_values(raw_lon)

    # 十進数への変換を追加して、Geminiとユーザーに分かりやすく提示
    if parsed_lat and len(parsed_lat) >= 3 and exif_data['GPSLatitudeRef']:
        lat_ref = str(exif_data['GPSLatitudeRef']).strip()
        lat_deg = convert_dms_to_decimal(parsed_lat, lat_ref)
        if lat_deg is not None:
            exif_data['GPSLatitude'] = f"{raw_lat} (十進法: {lat_deg:.6f}°)"
        else:
            exif_data['GPSLatitude'] = str(raw_lat)
    else:
        exif_data['GPSLatitude'] = str(raw_lat) if raw_lat else None

    if parsed_lon and len(parsed_lon) >= 3 and exif_data['GPSLongitudeRef']:
        lon_ref = str(exif_data['GPSLongitudeRef']).strip()
        lon_deg = convert_dms_to_decimal(parsed_lon, lon_ref)
        if lon_deg is not None:
            exif_data['GPSLongitude'] = f"{raw_lon} (十進法: {lon_deg:.6f}°)"
        else:
            exif_data['GPSLongitude'] = str(raw_lon)
    else:
        exif_data['GPSLongitude'] = str(raw_lon) if raw_lon else None

    exif_data['GPSAltitude'] = find_val('GPS GPSAltitude', 'GPSAltitude')
    exif_data['GPSTimeStamp'] = find_val('GPS GPSTimeStamp', 'GPSTimeStamp')
    exif_data['GPSSpeedRef'] = find_val('GPS GPSSpeedRef', 'GPSSpeedRef')
    exif_data['GPSSpeed'] = find_val('GPS GPSSpeed', 'GPSSpeed')
    exif_data['GPSImgDirectionRef'] = find_val('GPS GPSImgDirectionRef', 'GPSImgDirectionRef')
    exif_data['GPSImgDirection'] = find_val('GPS GPSImgDirection', 'GPSImgDirection')
    exif_data['GPSDateStamp'] = find_val('GPS GPSDateStamp', 'GPSDateStamp')
    
    # Positioning Error
    exif_data['GPSHPositioningError'] = find_val(
        ['GPS GPSHPositioningError', 'EXIF GPSHPositioningError'], 
        'GPSHPositioningError'
    )

    # 35mm換算焦点距離
    exif_data['FocalLengthIn35mmFormat'] = find_val(
        ['EXIF FocalLengthIn35mmFilm', 'EXIF FocalLengthIn35mmFormat'], 
        ['FocalLengthIn35mmFilm', 'FocalLengthIn35mmFormat']
    )

    # AccelerationVector (Apple独自のMakerNoteから抽出)
    acc_val = None
    for k, v in tags.items():
        k_lower = k.lower()
        if 'accelerationvector' in k_lower or ('makernote' in k_lower and '0x0008' in k_lower):
            acc_val = v
            break
    exif_data['AccelerationVector'] = acc_val

    # Orientation (画像の回転補正に使用される)
    exif_data['Orientation'] = find_val('Image Orientation', 'Orientation')

    # 出力用にNoneを「未検出」に置換
    formatted_exif = {}
    for k, v in exif_data.items():
        formatted_exif[k] = str(v) if v is not None else "未検出"

    return formatted_exif

# ==========================================
#      空間セマンティック RAG モジュール
# ==========================================

def get_16_compass_direction(bearing):
    """
    方位角（0〜360度、北=0）を日本語の16方位に変換します。
    """
    directions = [
        "北", "北北東", "北東", "東北東",
        "東", "東南東", "南東", "南南東",
        "南", "南南西", "南西", "西南西",
        "西", "西北西", "北西", "北北西"
    ]
    idx = int((bearing + 11.25) / 22.5) % 16
    return directions[idx]

def get_relative_position_description(cam_dir, distance, bearing):
    """
    撮影者のカメラの向き（cam_dir）とPOIの方位（bearing）、距離から、
    物理的な相対位置関係を言葉で表現し、トポロジーの誤認を防ぎます。
    """
    compass_poi = get_16_compass_direction(bearing)
    
    if cam_dir is None:
        return f"撮影位置から見て【{compass_poi}方向、約{distance:.1f}メートル】の位置"
        
    # カメラの向きを基準とした、POIへの相対角度
    rel_angle = (bearing - cam_dir + 360.0) % 360.0
    
    # 前後左右の幾何学的判定
    if rel_angle <= 22.5 or rel_angle >= 337.5:
        rel_pos = "カメラの向いている正面（ほぼ目の前）"
    elif 22.5 < rel_angle <= 67.5:
        rel_pos = "カメラの斜め右手前方"
    elif 67.5 < rel_angle <= 112.5:
        rel_pos = "カメラの右側方向"
    elif 112.5 < rel_angle <= 157.5:
        rel_pos = "カメラの右斜め後ろ側"
    elif 157.5 < rel_angle <= 202.5:
        rel_pos = "真後ろ（背後）"
    elif 202.5 < rel_angle <= 247.5:
        rel_pos = "カメラの左斜め後ろ側"
    elif 247.5 < rel_angle <= 292.5:
        rel_pos = "カメラの左側方向"
    else:
        rel_pos = "カメラの斜め左手前方"
        
    compass_cam = get_16_compass_direction(cam_dir)
    return f"撮影地点から見て【{rel_pos}（物理的な方角は{compass_poi}方向、直線距離約{distance:.1f}m）】です。※あなたの構えるカメラは現在【{compass_cam}方向（{cam_dir:.1f}°）】を向いています。"

def calculate_distance_and_bearing(lat1, lon1, lat2, lon2):
    """
    ハバース法で2点間の距離(m)を計算し、
    同時に点1から見た点2の方位角(0~360度、北=0, 東=90, 南=180, 西=270)を計算します。
    """
    R = 6371000.0  # 地球の半径 (m)
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    
    # 距離の計算
    a = math.sin(delta_phi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    distance = R * c
    
    # 方位角 (Bearing) の計算
    y = math.sin(delta_lambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(delta_lambda)
    bearing_rad = math.atan2(y, x)
    bearing_deg = (math.degrees(bearing_rad) + 360.0) % 360.0
    
    return distance, bearing_deg

def angular_difference(angle1, angle2):
    """
    2つの角度の間の最小の差（0〜180度）を返します。
    """
    diff = abs(angle1 - angle2) % 360
    return 180 - abs(diff - 180)

def fetch_nearby_wikidata(lat, lon, radius_km=0.15):
    """
    指定座標の周辺にあるWikidataアイテムと日本語WikipediaのURL、命名由来、創設年、設計者、および位置する行政区画を
    SPARQLを使用して一括取得します（Wikidata APIのポリシーに準拠するためUser-Agentを必須設定）。
    """
    endpoint_url = "https://query.wikidata.org/sparql"
    
    sparql_query = f"""
    SELECT DISTINCT ?item ?itemLabel ?itemDescription ?lat ?lon ?wikipediaUrl ?namedAfterLabel ?inception ?architectLabel ?adminAreaLabel WHERE {{
      SERVICE wikibase:around {{
        ?item wdt:P625 ?location .
        bd:serviceParam wikibase:center "Point({lon} {lat})"^^geo:wktLiteral .
        bd:serviceParam wikibase:radius "{radius_km}" .
      }}
      ?item p:P625 [ ps:P625 ?location ; psv:P625 [ wikibase:geoLatitude ?lat ; wikibase:geoLongitude ?lon ] ] .
      
      # 位置する行政区画（区名・市町村名など）を取得して地理の混同・でっち上げを防止
      OPTIONAL {{ ?item wdt:P131 ?adminArea . }}
      
      # 日本語WikipediaのURLを取得
      OPTIONAL {{
        ?wikipediaUrl schema:about ?item .
        FILTER (SUBSTR(STR(?wikipediaUrl), 1, 25) = "https://ja.wikipedia.org/")
      }}
      
      # 歴史セマンティクス（命名由来、創設年、設計者・創設者等）の取得
      OPTIONAL {{ ?item wdt:P138 ?namedAfter . }}
      OPTIONAL {{ ?item wdt:P571 ?inception . }}
      OPTIONAL {{ ?item wdt:P84 ?architect . }}
      
      SERVICE wikibase:label {{ 
        bd:serviceParam wikibase:language "ja,en". 
        ?item rdfs:label ?itemLabel .
        ?item schema:description ?itemDescription .
        ?namedAfter rdfs:label ?namedAfterLabel .
        ?architect rdfs:label ?architectLabel .
        ?adminArea rdfs:label ?adminAreaLabel .
      }}
    }}
    LIMIT 15
    """
    
    headers = {
        'User-Agent': 'AI-ExifTourismExplainer/2.0 (contact@example.com; secure-RAG-agent)',
        'Accept': 'application/sparql-results+json'
    }
    
    try:
        response = requests.get(endpoint_url, params={'query': sparql_query}, headers=headers, timeout=8)
        if response.status_code != 200:
            return []
        
        data = response.json()
        results = []
        for row in data.get('results', {}).get('bindings', []):
            item_id = row.get('item', {}).get('value', '').split('/')[-1]
            results.append({
                'qid': item_id,
                'name': row.get('itemLabel', {}).get('value', '不明なスポット'),
                'description': row.get('itemDescription', {}).get('value', ''),
                'lat': float(row.get('lat', {}).get('value', 0.0)),
                'lon': float(row.get('lon', {}).get('value', 0.0)),
                'wikipedia_url': row.get('wikipediaUrl', {}).get('value', None),
                'named_after': row.get('namedAfterLabel', {}).get('value', None),
                'inception': row.get('inception', {}).get('value', None),
                'architect': row.get('architectLabel', {}).get('value', None),
                'admin_area': row.get('adminAreaLabel', {}).get('value', None)
            })
        return results
    except Exception as e:
        print(f"[RAG空間検索エラー] Wikidata SPARQLクエリに失敗しました: {e}", file=sys.stderr)
        return []

def fetch_nearby_osm_poi(lat, lon, radius_m=300):
    """
    Overpass APIを使用して、指定座標周辺のOpenStreetMap地物（ミクロな店舗、路地、橋、境内、石碑、バス停等）を取得します。
    地塩寮のような、OSM上に建物ポリゴン（Way）や敷地としてのみ登録されている建物地物を網羅するため、
    名前（nameタグ）を持つすべての建物（building）や学生宿舎（dormitory）も検索対象に追加します。
    重心を取得するため 'out body center;' を指定し、正確な座標を導き出します。
    """
    url = "https://overpass-api.de/api/interpreter"
    
    query = f"""
    [out:json][timeout:12];
    (
      node["tourism"](around:{radius_m},{lat},{lon});
      way["tourism"](around:{radius_m},{lat},{lon});
      node["historic"](around:{radius_m},{lat},{lon});
      way["historic"](around:{radius_m},{lat},{lon});
      node["amenity"~"place_of_worship|restaurant|cafe|bus_station"](around:{radius_m},{lat},{lon});
      way["amenity"~"place_of_worship|restaurant|cafe|bus_station"](around:{radius_m},{lat},{lon});
      node["highway"~"bus_stop"](around:{radius_m},{lat},{lon});
      node["shop"~"mall|department_store|souvenir|craft|art|tea"](around:{radius_m},{lat},{lon});
      way["highway"="bridge"](around:{radius_m},{lat},{lon});
      
      # 名前付きの建物（building=yes, dormitory, residential等）のノード、ウェイ、リレーションを完全網羅
      node["building"]["name"](around:{radius_m},{lat},{lon});
      way["building"]["name"](around:{radius_m},{lat},{lon});
      relation["building"]["name"](around:{radius_m},{lat},{lon});
      
      # その他、宿舎・文化財として個別にマッピングされている可能性がある名前付き地物
      node["residential"~"university|dormitory|hostel"]["name"](around:{radius_m},{lat},{lon});
      way["residential"~"university|dormitory|hostel"]["name"](around:{radius_m},{lat},{lon});
    );
    out body center;
    """
    
    headers = {
        'User-Agent': 'AI-ExifTourismExplainer/2.0 (contact@example.com)'
    }
    
    try:
        response = requests.post(url, data={'data': query}, headers=headers, timeout=10)
        if response.status_code != 200:
            return []
        
        data = response.json()
        elements = data.get('elements', [])
        
        results = []
        for elem in elements:
            tags = elem.get('tags', {})
            name = tags.get('name') or tags.get('name:ja')
            if not name:
                continue
                
            elem_lat = elem.get('lat') or elem.get('center', {}).get('lat')
            elem_lon = elem.get('lon') or elem.get('center', {}).get('lon')
            if elem_lat is None or elem_lon is None:
                continue
                
            osm_type = "観光・歴史施設"
            if "place_of_worship" in tags.get('amenity', ''):
                osm_type = "寺社仏閣・境内細部"
            elif "bridge" in tags.get('highway', ''):
                osm_type = "橋梁"
            elif "bus_stop" in tags.get('highway', '') or "bus_station" in tags.get('amenity', ''):
                osm_type = "停留所・駅"
            elif tags.get('shop') or tags.get('amenity') in ['restaurant', 'cafe']:
                osm_type = "店舗・飲食店"
            elif tags.get('historic'):
                osm_type = "史跡・石碑・案内板"
            elif tags.get('building') or tags.get('residential') in ['university', 'dormitory', 'hostel']:
                # 建物や宿舎、寮などの分類
                osm_type = "建物・学生宿舎・寮"
                
            results.append({
                'source': 'OSM',
                'name': name,
                'type': osm_type,
                'description': tags.get('description') or tags.get('historic', '') or tags.get('tourism', '') or f"OSM地物 ({osm_type})",
                'lat': elem_lat,
                'lon': elem_lon,
                'wikidata': tags.get('wikidata'),
                'wikipedia': tags.get('wikipedia')
            })
        return results
    except Exception as e:
        print(f"[RAG空間検索警告] Overpass API(OSM)でのPOI取得に失敗しました: {e}", file=sys.stderr)
        return []

def fetch_nearby_candidates_combined(lat, lon, start_radius_m=100, max_radius_m=500, max_candidates=10):
    """
    指定座標から、候補数に応じて段階的に検索半径を広げながら、
    WikidataとOpenStreetMapの周辺候補を重複排除しながら蓄積ロードします（100m -> 300m -> 500m）。
    """
    radius = start_radius_m
    candidate_map = {} # キー: qid または osm一意キー

    def get_candidate_key(c):
        if c.get('qid'):
            return f"wikidata:{c['qid']}"
        return f"osm:{c.get('name')}:{round(float(c.get('lat', 0)), 6)}:{round(float(c.get('lon', 0)), 6)}"

    while radius <= max_radius_m:
        print(f"[RAG段階的検索] 検索半径 {radius}m 内で候補を収集中...")
        
        wikidata_places = fetch_nearby_wikidata(lat, lon, radius_km=radius / 1000.0)
        osm_places = fetch_nearby_osm_poi(lat, lon, radius_m=radius)
        
        # 1. Wikidata候補の蓄積
        for w in wikidata_places:
            c_data = {
                'source': 'Wikidata',
                'name': w['name'],
                'description': w['description'] or 'Wikidata登録スポット',
                'lat': w['lat'],
                'lon': w['lon'],
                'wikipedia_url': w['wikipedia_url'],
                'inception': w['inception'],
                'named_after': w['named_after'],
                'architect': w['architect'],
                'admin_area': w['admin_area'] or '不明',
                'qid': w['qid']
            }
            key = get_candidate_key(c_data)
            if key not in candidate_map:
                candidate_map[key] = c_data
                
        # 2. OSM候補の蓄積（言語コード対応 of quote URL化 ＆ QID優先 ＆ 名前+距離30mによるマージ重複排除）
        for o in osm_places:
            osm_wikipedia_url = osm_wikipedia_to_url(o.get('wikipedia'))
            c_data = {
                'source': f"OSM ({o['type']})",
                'name': o['name'],
                'description': o['description'] or f"OSM登録地物 ({o['type']})",
                'lat': o['lat'],
                'lon': o['lon'],
                'wikipedia_url': osm_wikipedia_url,
                'inception': None,
                'named_after': None,
                'architect': None,
                'admin_area': '不明 (近接OSM地物)',
                'qid': o.get('wikidata')
            }
            
            is_dup = False
            
            # a) QIDが判明している場合は最優先でマージ
            if c_data['qid']:
                target_key = f"wikidata:{c_data['qid']}"
                if target_key in candidate_map:
                    is_dup = True
                    existing = candidate_map[target_key]
                    if not existing['description'] or existing['description'] == 'Wikidata登録スポット':
                        if c_data['description']:
                            existing['description'] = c_data['description']
                    if not existing['wikipedia_url'] and c_data['wikipedia_url']:
                        existing['wikipedia_url'] = c_data['wikipedia_url']
            
            # b) QIDが不一致、またはない場合は「名前類似 ＋ 距離30m以内」でのみ同一と判定
            if not is_dup:
                for existing_key, existing in list(candidate_map.items()):
                    if is_same_place_by_name_and_distance(
                        c_data['name'], c_data['lat'], c_data['lon'],
                        existing['name'], existing['lat'], existing['lon'],
                        max_dist_m=30
                    ):
                        is_dup = True
                        if not existing['description'] or existing['description'] == 'Wikidata登録スポット':
                            if c_data['description']:
                                existing['description'] = c_data['description']
                        if not existing['wikipedia_url'] and c_data['wikipedia_url']:
                            existing['wikipedia_url'] = c_data['wikipedia_url']
                        break
                        
            # 重複判定を抜けた場合のみマップへ安全に追加
            if not is_dup:
                key = get_candidate_key(c_data)
                if key not in candidate_map:
                    candidate_map[key] = c_data
                    
        # 十分な候補数（5件以上）が確保できたら、この半径で拡張を確定終了
        if len(candidate_map) >= 5:
            print(f"[RAG段階的検索] 半径 {radius}m にて十分な候補数（{len(candidate_map)}件）を確保しました。拡張を確定終了します。")
            break
            
        if radius == 100:
            radius = 300
        elif radius == 300:
            radius = 500
        else:
            break
            
    all_candidates = list(candidate_map.values())
    return all_candidates[:max_candidates]

def score_and_rank_candidates(candidates, lat_cam, lon_cam, img_direction, positioning_error_m=15.0):
    """
    各候補に対して、物理距離、撮影カメラ方向（ImgDirection）との角度差、メタデータのリッチさ
    などから多次元的に総合スコアを計算し、最も妥当な順にランク付けします。
    
    【GPS誤差を考慮した正面救済ロジック】
    至近距離撮影の場合、位置の微小なブレによって「実際は正面なのに計算上は背後(angle_diff > 90.0)」
    になってしまう幾何学的現象が発生します。
    そのため、距離が「GPS誤差精度の2倍（positioning_error_m * 2）」以下の超至近距離である場合は、
    背後ペナルティを完全に免除し、緩やかに救済します。
    """
    scored_list = []
    # 救済を適用する距離しきい値（GPS精度の2倍、最低でも20mは確保）
    gps_save_threshold = max(20.0, positioning_error_m * 2.0)
    
    for c in candidates:
        dist, bearing = calculate_distance_and_bearing(lat_cam, lon_cam, c['lat'], c['lon'])
        c['distance'] = dist
        c['bearing'] = bearing
        c['compass_direction'] = get_16_compass_direction(bearing)
        
        # 1. 距離スコア（150m以内を強く優遇する減衰モデル、最大40点）
        dist_score = max(0.0, 40.0 * math.exp(-dist / 150.0))
        
        # 2. 撮影方向との角度差 (正面重視、真横・背後は徹底的に排除)
        angle_diff = None
        angle_score = 0.0
        if img_direction is not None:
            angle_diff = angular_difference(img_direction, bearing)
            c['angle_diff'] = angle_diff
            
            if angle_diff <= 30.0:
                angle_score = 45.0  # カメラ正面方向（画角内）を強力に優遇
            elif angle_diff <= 60.0:
                angle_score = 20.0  # 斜め前方
            elif angle_diff <= 90.0:
                angle_score = 5.0   # ほぼ横方向
            else:
                # 角度差が90度を超える「背後」の候補の場合
                # GPS精度の2倍以内の距離であれば、測位ブレによる方位角逆転とみなしてペナルティを免除
                if dist <= gps_save_threshold:
                    angle_score = 5.0  # ペナルティ（-20）を免除し、横方向と同等のスコアで救済
                else:
                    angle_score = -20.0 # 真に背後に存在する死角スポットへの厳密なマイナスペナルティ
        else:
            c['angle_diff'] = None
            angle_score = 0.0
            
        # 3. メタデータ（Wikipediaの有無など、最大10点）
        metadata_score = 10.0 if c.get('wikipedia_url') else 0.0
        
        total_score = dist_score + angle_score + metadata_score
        c['score'] = total_score
        
        c['relative_position'] = get_relative_position_description(img_direction, dist, bearing)
        scored_list.append(c)
        
    scored_list.sort(key=lambda x: x['score'], reverse=True)
    return scored_list

def fetch_wikipedia_summary(wikipedia_url):
    """
    特定された日本語WikipediaのURLからタイトルを逆算し、MediaWiki API（TextExtracts）を使って
    100%正しいリード導入要約（プレーンテキスト）をリアルタイムに引き抜きます。
    """
    if not wikipedia_url:
        return None
    try:
        title_encoded = wikipedia_url.split('/wiki/')[-1]
        title = requests.utils.unquote(title_encoded)
        
        api_url = "https://ja.wikipedia.org/w/api.php"
        params = {
            "action": "query",
            "format": "json",
            "prop": "extracts",
            "exintro": True,
            "explaintext": True,
            "titles": title,
            "redirects": 1
        }
        
        headers = {
            'User-Agent': 'AI-ExifTourismExplainer/2.0 (contact@example.com)'
        }
        
        res = requests.get(api_url, params=params, headers=headers, timeout=5)
        pages = res.json().get("query", {}).get("pages", {})
        for page_id, page_data in pages.items():
            if page_id != "-1":
                return page_data.get("extract", "")
        return None
    except Exception as e:
        print(f"[RAG空間検索エラー] Wikipedia要約の取得に失敗しました: {e}", file=sys.stderr)
        return None

def get_available_gemini_models(api_key):
    """
    APIキーを使用して、利用可能なGeminiモデルのリストを動的に取得します。
    API/SDK側の不具合（supported_methodsが空で返ってくるバグ）を考慮し、
    モデル名に 'gemini' が含まれるものは基本的に generateContent 対応とみなしてロードします。
    """
    if not api_key:
        return []
    try:
        client = genai.Client(api_key=api_key)
        models = client.models.list()
        gemini_models = []
        
        print("\n" + "-"*50)
        print(" [Model Detection] Gemini APIから取得した生モデル一覧の確認：")
        
        for m in models:
            name = m.name.removeprefix("models/")
            methods = getattr(m, 'supported_methods', [])
            print(f"  - Model: {name} (supported_methods: {methods})")
            
            # geminiシリーズの生成モデル（埋め込み用、特殊な非テキスト系モデルを除く）
            if "gemini" in name:
                if "embedding" in name or "bidi" in name:
                    continue
                
                display_name = getattr(m, 'display_name', name)
                
                # 重複登録を防ぐ
                if not any(item['name'] == name for item in gemini_models):
                    gemini_models.append({
                        'name': name,
                        'display_name': display_name
                    })
                    
        print(f" [Model Detection] コンテンツ生成用候補に選定されたモデル数: {len(gemini_models)}")
        print("-"*50 + "\n")
        
        # 万が一APIキーは通るがリストが何らかの理由で空になった場合の動的救済措置
        if not gemini_models:
            print("[Exifパース警告] 該当するGeminiモデルがフィルタから検出されなかったため、標準モデルリストをロードします。")
            gemini_models = [
                {'name': 'gemini-2.5-flash', 'display_name': 'Gemini 2.5 Flash'},
                {'name': 'gemini-2.5-pro', 'display_name': 'Gemini 2.5 Pro'},
                {'name': 'gemini-1.5-pro', 'display_name': 'Gemini 1.5 Pro'}
            ]
        
        gemini_models.sort(key=lambda x: x['name'])
        return gemini_models
    except Exception as e:
        # APIキーが無効である、あるいは通信エラーなどの具体的な例外内容をコンソール（ターミナル）に出力
        print("\n" + "="*70)
        print(f" [FATAL ERROR] APIモデルリスト取得中に例外が発生しました。")
        print(f" エラー詳細: {str(e)}")
        print(" APIキーの綴りが合っているか、環境変数・画面入力のキーを再度ご確認ください。")
        print("="*70 + "\n")
        return []

@app.route('/api/models', methods=['POST'])
def api_models():
    """
    非同期に送られてきたAPIキーに基づいて、利用可能モデル一覧を返すAPIエンドポイント。
    フロントエンドからAPIキーの送信がない場合は、サーバー側の環境変数を安全に使用します。
    """
    data = request.get_json() or {}
    api_key = data.get('api_key')
    
    # 画面側が空欄（サーバー側の環境変数を使用する状態）なら、環境変数キーでモデルを引く（キー本体は画面へ返却されません）
    if not api_key:
        api_key = os.environ.get("GEMINI_API_KEY", "")
        
    if not api_key:
        return jsonify({'error': 'API key is required'}), 400
    
    models = get_available_gemini_models(api_key)
    return jsonify({'models': models})

def call_gemini_api(api_key, image_bytes, exif_dict, user_text, model_name, ranked_candidates=None):
    """
    最新のgoogle-genai SDKを使用して、最高性能のマルチモーダル推論を行います。
    周辺の物理候補リスト（Wikidata/Wikipedia/OSM）を引き渡し、Gemini自身に画像特徴と照合・同定
    させ、不確実性を自律管理したプロフェッショナル解説文を生成します。
    """
    client = genai.Client(api_key=api_key)
    
    # Exif情報を文字列化
    exif_text_block = ""
    for k, v in exif_dict.items():
        exif_text_block += f"- {k}: {v}\n"

    # システムプロンプト（遵守事項）
    system_prompt = """- あなたのペルソナ
    - あなたは古今東西の森羅万象に精通し、各種内容をわかりやすく解説する専門家です
- 遵守すること
    - 下記のExif情報に沿った推論を行うこと
    - GPSLatitudeRef, GPSLatitude, GPSLongitudeRef, GPSLongitude, GPSAltitude を参考にすること
        - ただし, GPSLatitude, GPSLongitudeに関しては、GPSHPositioningErrorに相当する誤差が生じることを踏まえた信用度とすること
        - ただし、GPSAltitude はGPSHPositioningErrorよりさらに誤差が大きい程度の確からしさだと知っておくこと
    - GPSImgDirectionRef, GPSImgDirection は100%信用して良い
    - GPSTimeStamp は100%信用して良い"""

    # ユーザーテキストの準備
    user_text_target = f"「{user_text}」" if user_text and user_text.strip() else "特になし（画像内の主な対象物を解説してください）"

    # 周辺複数候補情報の構造化
    rag_info_block = ""
    if ranked_candidates:
        candidates_text = ""
        for idx, c in enumerate(ranked_candidates):
            wiki_summary = c.get('wikipedia_summary') or '要約なし（または未ロード）'
            wiki_snippet = (wiki_summary[:200] + "...") if len(wiki_summary) > 200 else wiki_summary
            
            candidates_text += f"""
[候補 {idx + 1}]
- スポット名称: {c['name']}
- 情報ソース: {c['source']} (QID/OSM: {c.get('qid', 'なし')})
- 物理的な位置関係: {c['relative_position']}
- 行政区画（エリア）: {c.get('admin_area', '不明')}
- 候補の短い説明: {c['description']}
- 歴史・創設年: {c.get('inception', '未定義')}
- 命名由来の事象・人物: {c.get('named_after', '未定義')}
- 設計者・創設者: {c.get('architect', '未定義')}
- 幾何学信頼スコア: {c['score']:.1f}
- Wikipedia歴史背景: 
  {wiki_snippet}
"""
        rag_info_block = f"""
【外部知識データベース（Wikidata/Wikipedia/OpenStreetMap）から算出された「撮影地点の周辺候補リスト」】
以下は、カメラを構えるあなたの周囲100〜500m圏内の物理座標と撮影方向から幾何学的に抽出された地物リストです。
【重要注意事項】
これらはあくまで周辺候補であり、情報が古かったり不正確であったり、あるいは画像中央の対象物と一致しない可能性があります。
以下の照合プロシージャに従って慎重に処理してください。

{candidates_text}

【照合・特定（同定）に関する厳重指示】
1. 【視覚ファクト優先の法則】画像の中央に実際に写っているピクセル特徴（看板の文字、形状、建築様式、周囲の風景、OCRで読める文字列など）は、テキスト候補情報よりも100%優先される「動かぬ事実（絶対）」です。
2. 【Wikipedia情報を絶対視しないこと】提供されたWikipedia歴史背景や候補説明は「参考資料」です。画像内のビジュアルやディテール、あるいは物理的な撮影方向（direction）と矛盾している場合は、Wikipediaの記述を無批判に鵜呑み（絶対視）にして解説を無理やり合わせようとしてはいけません。
3. 画像内容と候補リストを冷徹に照合し、情報に乖離や不自然さがある、あるいは確信度が低い場合は、決して断定せず、「周辺には〜が登録されていますが、この建物は外観から判断して〜と推定されます（Wikipediaに〜とあるものとは仕様が異なります）」など、批判的に検証した上で不確実性を厳格に管理した解説を生成してください。
4. 解説の中で別の区や距離の離れたエリア（例：東山区にあるのに南区東九条、など）の地名と強引にマッシュアップすることは100%厳禁とします。

【解説レポートの最後に、以下のフォーマットを必ず3行で追記してください】
---
■特定結果: [採用・同定した候補名（特定できない場合は 該当なし）] (同定確信度: [高/中/低])
■同定根拠: [画像ピクセルと候補の何が一致・不一致となったか、Wikipedia記述との乖離がどこにあったかを簡潔に1行で説明]
"""

    # ユーザープロンプト（解説の作成指示、遡った由来、道案内など）
    user_prompt = f"""(撮影場所や撮影向き情報が付属する)与えられた画像の中央に写っている対象物に関連する、
- 対象物に関する意外でおもしろい解説
    - 知るとおもしろいことや, 単純に考えたこととは相違する、普通には知われていないと考えられる蘊蓄
        - 意外性というのは「普通であれば~なんだろうと考えますよね？けれど実は違うのです」といったことです
            - 例としては、東山安井にあるから安井金比羅宮という名称だと思いますよね？けれど、実は違うんです、というようなことです
        - たとえば、歴史的に, なぜその対象物がそこにあるのか、現在に至る解説。あるいは、名前の理由・つながり
            - 解説を行う際は、現在に至る過程だけでなく、さらに「ひとつ前」に遡る
            - 例として, たとえば丸福樓という建物を紹介する際には、その建物を社屋としてかつて使っていた任天堂が、昔は丸福任天堂かるた株式会社と称していたことに由来するなど、「ひとつ遡った”由来”や"原因"」は納得感のために重要です）
        - 普通とは違う「見たことがないもの」「何に使うかわからないもの」への解説は、知るとおおもしろいことの例です
            - 例として, たとえば京都では”多くの道路も橋も東西南北に沿います。けれど、それが違っていれば、何か原因や理由があるので、それを解説します
    - 解説内容に関連する場所が近くにあれば、その場所を紹介する（その際の道案内は, 撮影場所や撮影向きを起点とすること）
    - {user_text_target} に関する内容を優先する
{rag_info_block}
【撮影された画像のExif情報】
{exif_text_block}"""

    # 画像をPIL.Imageで開き、Geminiに渡す
    pil_image = Image.open(io.BytesIO(image_bytes))
    
    # API呼び出し
    response = client.models.generate_content(
        model=model_name,
        contents=[pil_image, user_prompt],
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.2  # 確実で事実に基づいた蘊蓄を生成するため低めに設定
        )
    )
    return response.text

@app.route('/', methods=['GET', 'POST'])
def index():
    # 環境変数にAPIキーがあるかチェック（有無フラグのみフロントに渡すため、キー文字列は秘匿します）
    env_api_key = os.environ.get("GEMINI_API_KEY", "")
    has_env_api_key = bool(env_api_key)
    
    # 起動時に環境変数のAPIキーがセットされている場合、初期候補モデルを取得
    initial_models = []
    if env_api_key:
        initial_models = get_available_gemini_models(env_api_key)
    
    if request.method == 'POST':
        # APIキーの取得：フォームに未入力の場合はサーバーの環境変数を使用
        api_key = request.form.get('api_key')
        if not api_key or api_key.strip() == "":
            api_key = env_api_key
            
        if not api_key:
            flash("Gemini APIキーを入力するか、環境変数 GEMINI_API_KEY を設定してください。")
            return redirect(url_for('index'))

        # 画像ファイルの取得
        if 'image_file' not in request.files:
            flash("画像ファイルがアップロードされていません。")
            return redirect(url_for('index'))
            
        file = request.files['image_file']
        if file.filename == '':
            flash("ファイルが選択されていません。")
            return redirect(url_for('index'))

        user_text = request.form.get('user_text', '')
        model_name = request.form.get('model_name', 'gemini-3.5-flash')

        try:
            image_bytes = file.read()
            
            # 1. Exifデータの抽出
            exif_dict = extract_exif_data(image_bytes)

            # 2. 添付コードに準拠し、Pillowで安全な回転（exif_transpose）とRGB色変換
            try:
                img = Image.open(io.BytesIO(image_bytes))
                img = ImageOps.exif_transpose(img)
                if img.mode != "RGB":
                    img = img.convert("RGB")
                filename = f"{uuid.uuid4().hex}.jpg"
                display_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                img.save(display_path, "JPEG", quality=95)
            except Exception as e:
                print(f"[表示用画像処理警告] 画面表示用の回転・形式補正に失敗しました: {e}", file=sys.stderr)
                # 失敗した場合はそのまま元のバイトデータを保存
                filename = f"{uuid.uuid4().hex}.jpg"
                display_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                with open(display_path, "wb") as out_f:
                    out_f.write(image_bytes)

            # ==========================================
            #       空間セマンティック RAG 処理の実行
            # ==========================================
            ranked_candidates = []
            lat_deg = None
            lon_deg = None
            img_direction = None
            
            lat_str = exif_dict.get('GPSLatitude', '')
            lon_str = exif_dict.get('GPSLongitude', '')
            
            if lat_str and "十進法:" in lat_str and lon_str and "十進法:" in lon_str:
                try:
                    # 1. 生のExif十進座標をパース
                    lat_deg = float(lat_str.split("十進法:")[1].split("°")[0].strip())
                    lon_deg = float(lon_str.split("十進法:")[1].split("°")[0].strip())
                    
                    # 2. Exifから撮影向き(GPSImgDirection)をパース（候補の有無に関わらず100%読み込むため、ここに配置）
                    dir_str = exif_dict.get('GPSImgDirection', '')
                    if dir_str and dir_str != "未検出":
                        try:
                            if '/' in dir_str:
                                num, den = map(float, dir_str.split('/'))
                                img_direction = num / den
                            else:
                                img_direction = float(dir_str)
                        except Exception:
                            img_direction = None
                            
                    # 3. Exifから測位誤差(GPSHPositioningError)をパース（候補の有無に関わらず100%読み込むため、ここに配置）
                    error_val = 15.0
                    error_str = exif_dict.get('GPSHPositioningError', '')
                    if error_str and error_str != "未検出":
                        try:
                            if '/' in error_str:
                                num, den = map(float, error_str.split('/'))
                                error_val = num / den
                            else:
                                error_val = float(error_str)
                        except Exception:
                            error_val = 15.0

                    # 4. 【幾何学的キャリブレーション】地塩寮のように周辺候補（RAG）が0件であった場合でも、
                    #    地図上への撮影者ピンの配置、および赤い視野画角コーンの描画を確実に動作させるため、
                    #    周辺候補検索の実行よりも前に、GPS現在地からの「1/2後退補正」を適用して座標を確定させます。
                    if img_direction is not None:
                        # 補正後退距離(m) = GPS測位誤差の1/2
                        d_calib = error_val * 0.5
                        
                        # カメラ向き（img_direction）の真逆（180度反転）のベクトル角
                        theta_back = (img_direction + 180.0) % 360.0
                        theta_rad = math.radians(theta_back)
                        
                        # 地球上の差分計算（生のGPS計測位置からの緯度・経度の度数変換）
                        delta_lat = (d_calib * math.cos(theta_rad)) / 111320.0
                        cos_lat = math.cos(math.radians(lat_deg))
                        delta_lon = (d_calib * math.sin(theta_rad)) / (111320.0 * cos_lat)
                        
                        # キャリブレーション（補正後撮影地点）座標に上書き
                        lat_deg = lat_deg + delta_lat
                        lon_deg = lon_deg + delta_lon
                        
                        print(f"[幾何学キャリブレーション] GPS誤差の1/2後退補正を実行しました。")
                        print(f"  - 生GPS位置: {lat_deg - delta_lat:.6f}, {lon_deg - delta_lon:.6f}")
                        print(f"  - 補正後撮影位置: {lat_deg:.6f}, {lon_deg:.6f} (後退距離: {d_calib:.1f}m, 補正方位: {theta_back:.1f}度)")

                    print(f"\n[RAG Relaunched] 補正後座標 緯度: {lat_deg}, 経度: {lon_deg} を基に統合空間検索を開始...")
                    
                    # 5. 補正済みの座標を起点として、段階的（動的）検索（100m -> 300m -> 500m）を実行
                    raw_candidates = fetch_nearby_candidates_combined(lat_deg, lon_deg, start_radius_m=100, max_radius_m=500, max_candidates=10)
                    
                    if raw_candidates:
                        # 6. 幾何学・メタデータ多次元スコアリング
                        ranked_candidates = score_and_rank_candidates(raw_candidates, lat_deg, lon_deg, img_direction, error_val)
                        
                        # 7. 効率化のため、スコア上位5つの候補に対してWikipedia要約をリアルタイム取得
                        print(f"[RAG Wikipedia連携] スコア上位5件のWikipedia要約（リード部）をロード中...")
                        for idx, c in enumerate(ranked_candidates[:5]):
                            if c.get('wikipedia_url'):
                                print(f"  - Loading Wikipedia: {c['name']} ({c['wikipedia_url']})")
                                c['wikipedia_summary'] = fetch_wikipedia_summary(c['wikipedia_url'])
                            else:
                                c['wikipedia_summary'] = None
                                
                        print(f"[RAG空間処理完了] スコア上位ターゲット: {ranked_candidates[0]['name']} (Score: {ranked_candidates[0]['score']:.1f})")
                    else:
                        print("[RAG空間検索] 周辺500m以内にWikidataおよびOpenStreetMapの登録POIはありませんでした。")
                except Exception as parse_err:
                    print(f"[RAG空間検索エラー] 十進座標のデコードに失敗しました: {parse_err}", file=sys.stderr)

            # 3. Gemini APIを呼び出して、解説文を生成（RAGコンテキストを安全に引き渡します）
            try:
                explanation_md = call_gemini_api(
                    api_key=api_key,
                    image_bytes=image_bytes,
                    exif_dict=exif_dict,
                    user_text=user_text,
                    model_name=model_name,
                    ranked_candidates=ranked_candidates
                )
            except Exception as api_err:
                print(f"[Gemini API呼び出しエラー] モデル {model_name} の呼び出しに失敗しました: {api_err}", file=sys.stderr)
                flash(f"モデル '{model_name}' ででの呼び出しに失敗しました。このAPIキーで確実に使用可能なモデルを再選択してください。詳細: {str(api_err)}")
                return redirect(url_for('index'))

            # Markdownを美しいHTMLに変換
            explanation_html = markdown.markdown(explanation_md)

            # 結果表示へ（デバッグ用候補リスト、およびLeaflet.js用の幾何学数値を安全に引き渡します）
            return render_template(
                'result.html',
                image_url=url_for('static', filename=f'uploads/{filename}'),
                explanation=explanation_html,
                exif_data=exif_dict,
                user_text=user_text,
                model_name=model_name,
                candidates=ranked_candidates,
                lat_deg=lat_deg,
                lon_deg=lon_deg,
                img_direction=img_direction
            )

        except Exception as e:
            flash(f"処理中にエラーが発生しました: {str(e)}")
            return redirect(url_for('index'))

    return render_template('index.html', has_env_api_key=has_env_api_key, initial_models=initial_models)

if __name__ == '__main__':
    # ポートの定義（5000番はmacOS of AirPlayと競合するため、5001番を使用します）
    PORT = 5001

    # ngrokの起動案内と自動トンネリング設定
    authtoken = os.environ.get("NGROK_AUTHTOKEN")
    if authtoken:
        try:
            from pyngrok import ngrok
            ngrok.set_auth_token(authtoken)
            public_url = ngrok.connect(PORT)
            print("\n" + "="*70)
            print(f" [NGROK] 外部アクセス用のパブリックトンネルが稼働しました！")
            print(f" スマホからアクセスするURL: {public_url}")
            print("="*70 + "\n")
        except Exception as e:
            print(f"[Warning] pyngrokの起動に失敗しました（authtokenが無効な可能性があります）: {e}", file=sys.stderr)
    else:
        print("\n" + "="*70)
        print(" [NGROK通知] 環境変数 'NGROK_AUTHTOKEN' が設定されていません。")
        print(" スマホから接続したい場合は、別途以下のコマンドを実行してパブリックURLを発行してください。")
        print(f" ->  ngrok http {PORT}")
        print("="*70 + "\n")

    # Anaconda環境やMacOSにおける競合を防ぐため、リローダーはオフ（use_reloader=False）
    # 0.0.0.0で公開し、外部（ngrok等）からのアクセスを受け入れます
    app.run(host='0.0.0.0', port=PORT, debug=True, use_reloader=False)