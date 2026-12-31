from datetime import datetime, timezone, timedelta
from decimal import Decimal
from uuid import uuid4
import pytest
from fastapi import HTTPException
from app.operations.schemas import Booking
from app.operations.routing import optimize
from test_manual_operations import booking, address

def test_route_intermediate_load_precedence_and_unknown_coordinates():
    first=booking(uuid4(),uuid4(),uuid4());second=booking(uuid4(),uuid4(),uuid4())
    for facts in [first,second]: facts['items'][0]['weight_kg']='80'
    stops=[s.model_dump(mode='json') for facts in [first,second] for s in Booking.model_validate(facts).stops]
    items=[i.model_dump(mode='json') for facts in [first,second] for i in Booking.model_validate(facts).items]
    vehicle={'payload_kg':'100','volume_m3':'10','length_cm':'100','width_cm':'100','height_cm':'100','pallet_capacity':2,'maximum_stops':4}
    plan=optimize(stops,items,vehicle,datetime.now(timezone.utc),None,480)
    assert all(Decimal(s['load_kg'])<=100 for s in plan['stops'])
    positions={s['stop_id']:i for i,s in enumerate(plan['stops'])}
    assert all(positions[item['pickup_id']]<positions[item['delivery_id']] for item in items)
    stops[0]['address']['latitude']=None
    with pytest.raises(HTTPException): optimize(stops,items,vehicle,datetime.now(timezone.utc),None,480)


def test_google_adapter_minimal_fields_and_incomplete_matrix(monkeypatch):
    import json
    from types import SimpleNamespace
    from app.operations import travel
    calls=[]
    class Reply:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,limit): return json.dumps([{'originIndex':0,'destinationIndex':1,'status':{},'condition':'ROUTE_EXISTS','duration':'120s'}]).encode()
    def open_request(request,timeout):
        calls.append(request)
        return Reply()
    monkeypatch.setenv('ROUTING_PROVIDER','google');monkeypatch.setenv('GOOGLE_ROUTES_API_KEY','unit-test-not-a-key')
    monkeypatch.setattr(travel.urllib.request,'urlopen',open_request)
    stops=[{'id':'a','address':address()},{'id':'b','address':address(lat=49.27)}]
    assert travel.matrix(None,SimpleNamespace(),stops)=={('a','b'):2.0}
    assert calls[0].get_header('X-goog-fieldmask')=='originIndex,destinationIndex,status,condition,duration'
    assert 'polyline' not in calls[0].data.decode()
    monkeypatch.setenv('ROUTING_PROVIDER','disabled')
    with pytest.raises(HTTPException): travel.matrix(None,SimpleNamespace(),stops)

def test_order_road_path_decodes_google_polyline(monkeypatch):
    import json
    from types import SimpleNamespace
    from app.operations import travel
    calls=[]
    class Reply:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        # Google's documented sample: (38.5,-120.2) -> (40.7,-120.95) -> (43.252,-126.453)
        def read(self,limit): return json.dumps({'routes':[{'polyline':{'encodedPolyline':'_p~iF~ps|U_ulLnnqC_mqNvxq`@'}}]}).encode()
    def open_request(request,timeout):
        calls.append(request); return Reply()
    monkeypatch.setenv('ROUTING_PROVIDER','google');monkeypatch.setenv('GOOGLE_ROUTES_API_KEY','unit-test-not-a-key')
    monkeypatch.setattr(travel.urllib.request,'urlopen',open_request)
    data=Booking.model_validate(booking(uuid4(),uuid4(),uuid4()))
    assert travel.order_road_path(None,SimpleNamespace(),data)==[[38.5,-120.2],[40.7,-120.95],[43.252,-126.453]]
    assert calls[0].get_header('X-goog-fieldmask')=='routes.polyline.encodedPolyline'
    monkeypatch.setenv('ROUTING_PROVIDER','demo')
    with pytest.raises(HTTPException): travel.order_road_path(None,SimpleNamespace(),data)
