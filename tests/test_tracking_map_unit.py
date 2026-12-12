from urllib.parse import parse_qs, urlsplit

from app.operations.tracking_map import map_url, rounded_road


def test_rounded_road_softens_turn_and_keeps_endpoints():
    road = [[49.0, -123.0], [49.0, -122.99], [49.01, -122.99]]
    rounded = rounded_road(road)
    assert rounded[0] == road[0]
    assert rounded[-1] == road[-1]
    assert len(rounded) > len(road)
    assert road[1] not in rounded
    assert rounded[1][0] == 49.0
    assert rounded[-2][1] == -122.99


def test_static_tracking_map_uses_black_markers_and_route():
    tracking = {
        'stops': [
            {'kind': 'PICKUP', 'address': {'latitude': 49.0, 'longitude': -123.0}},
            {'kind': 'DROPOFF', 'address': {'latitude': 49.01, 'longitude': -122.99}},
        ],
        'location': {'latitude': 49.005, 'longitude': -122.995},
    }
    query = parse_qs(urlsplit(map_url(tracking, 'encoded-road', 'server-key')).query)
    assert query['path'] == ['color:0x000000|weight:5|enc:encoded-road']
    assert len(query['markers']) == 3
    assert all(marker.startswith('color:0x000000|') for marker in query['markers'])
