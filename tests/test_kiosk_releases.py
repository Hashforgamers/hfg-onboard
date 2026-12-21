import ast
import re
from pathlib import Path
from urllib.parse import urlsplit,parse_qs,urlencode
import pytest

source=Path(__file__).resolve().parents[1]/'services/kiosk_releases.py'
tree=ast.parse(source.read_text())
node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='validate_release')
scope={'re':re,'urlsplit':urlsplit,'parse_qs':parse_qs,'urlencode':urlencode}
exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),'exec'),scope)
validate=scope['validate_release']
BUILD='https://github.com/zeyan-ansari/hashdashpc/actions/runs/37220882347/artifacts/11309578734'
ASSET='https://github.com/zeyan-ansari/hashdashpc/releases/download/v1.2.0/HashDash.exe'


def test_actions_link_can_be_saved_as_draft_reference():
    assert validate({'version':'1.2.0','source_url':BUILD})['download_url']==''


def test_release_installer_can_be_saved():
    assert validate({'version':'1.2.0','source_url':BUILD,'download_url':ASSET})['download_url']==ASSET


@pytest.mark.parametrize('url',[BUILD,'javascript:alert(1)','https://github.com.evil.test/app.exe','https://user:pass@github.com/a/b/releases/download/v1/app.exe',ASSET+'?token=secret'])
def test_rejects_non_installer_and_credential_links(url):
    with pytest.raises(ValueError):validate({'version':'1.2.0','source_url':BUILD,'download_url':url})


def test_rejects_missing_version():
    with pytest.raises(ValueError):validate({'source_url':BUILD})


@pytest.mark.parametrize('available',[False,True])
def test_activation_preserves_current_version_when_download_is_private(monkeypatch,available):
    from flask import Flask,jsonify,current_app
    from types import SimpleNamespace
    import requests
    controller=source.parents[1]/'controllers/super_admin_controller.py'
    activation=next(n for n in ast.parse(controller.read_text()).body if isinstance(n,ast.FunctionDef) and n.name=='activate_kiosk_release')
    activation.decorator_list=[]
    calls=[]
    class Session:
        def execute(self,sql,params=None):
            calls.append(str(sql))
            return SimpleNamespace(scalar=lambda:ASSET)
        def rollback(self): calls.append('ROLLBACK')
        def commit(self): calls.append('COMMIT')
    class Asset:
        status_code=200 if available else 404
        headers={'Content-Type':'application/octet-stream'}
        def __enter__(self): return self
        def __exit__(self,*args): pass
    monkeypatch.setattr(requests,'head',lambda *args,**kwargs:Asset())
    scope={'db':SimpleNamespace(session=Session()),'jsonify':jsonify,'current_app':current_app}
    exec(compile(ast.Module(body=[activation],type_ignores=[]),str(controller),'exec'),scope)
    with Flask(__name__).app_context():
        result=scope['activate_kiosk_release'](7)
        if available:
            assert result.json['success'] is True
            assert calls[-1]=='COMMIT'
            assert len([sql for sql in calls if sql.startswith('UPDATE')])==2
        else:
            assert result[1]==400
            assert 'ROLLBACK' in calls
            assert not any(sql.startswith('UPDATE') for sql in calls)
    assert calls[0].startswith('LOCK TABLE')


@pytest.mark.parametrize('link',[
 'https://drive.google.com/file/d/abc_123-Z/view?usp=sharing',
 'https://drive.google.com/open?id=abc_123-Z',
 'https://drive.google.com/uc?export=download&id=abc_123-Z',
])
def test_drive_installer_without_github_source(link):
    result=validate({'version':'1.2.1','download_url':link})
    assert result['source_url']==''
    assert result['download_url']=='https://drive.google.com/file/d/abc_123-Z/view'


def test_drive_resource_key_is_preserved():
    result=validate({'version':'1.2.1','download_url':'https://drive.google.com/file/d/abc123/view?usp=sharing&resourcekey=0-KEY'})
    assert result['download_url'].endswith('?resourcekey=0-KEY')


@pytest.mark.parametrize('link',['https://drive.google.com/drive/folders/abc','https://drive.google.com.evil.test/file/d/abc/view','https://drive.google.com/file/d/abc/view?token=secret'])
def test_rejects_invalid_drive_links(link):
    with pytest.raises(ValueError):validate({'version':'1.2.1','download_url':link})


def _helpers():
    import os
    from urllib.parse import quote
    tree=ast.parse(source.read_text())
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ('kiosk_download_url','direct_download_url')]
    for n in nodes:
        n.args.defaults=[ast.Constant('https://hfg-onboard.onrender.com')] if n.name=='kiosk_download_url' else n.args.defaults
    found={'re':re,'urlsplit':urlsplit,'parse_qs':parse_qs,'urlencode':urlencode,'quote':quote,'os':os}
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes,type_ignores=[])),str(source),"exec"),found)
    return found['kiosk_download_url'],found['direct_download_url']


def test_kiosk_gets_github_asset_as_is():
    kiosk,_=_helpers()
    assert kiosk('1.2.31+40',ASSET)==ASSET


def test_kiosk_gets_drive_installer_through_onboard():
    kiosk,_=_helpers()
    assert kiosk('1.2.31+40','https://drive.google.com/file/d/abc_123-Z/view')=='https://hfg-onboard.onrender.com/api/kiosk/releases/1.2.31%2B40/installer'


def test_kiosk_gets_nothing_without_installer():
    kiosk,_=_helpers()
    assert kiosk('1.2.31','')==''


def test_drive_link_becomes_direct_download():
    _,direct=_helpers()
    assert direct('https://drive.google.com/file/d/abc_123-Z/view?resourcekey=0-KEY')=='https://drive.usercontent.google.com/download?id=abc_123-Z&export=download&confirm=t&resourcekey=0-KEY'
    assert direct(ASSET)==ASSET
