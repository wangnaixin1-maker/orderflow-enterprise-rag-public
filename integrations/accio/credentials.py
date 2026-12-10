"""OrderFlow-only local credentials, DPAPI CurrentUser protected; never platform token storage."""
import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
from integrations.accio.connector import Profile,ConnectorFault

class Blob(C.Structure):_fields_=[('size',W.DWORD),('data',C.POINTER(C.c_ubyte))]

def _crypt(data,protect):
    if os.name!='nt':raise ConnectorFault('WINDOWS_CREDENTIAL_STORE_REQUIRED')
    raw=C.create_string_buffer(data);source=Blob(len(data),C.cast(raw,C.POINTER(C.c_ubyte)));target=Blob()
    crypt=C.WinDLL('crypt32',use_last_error=True);kernel=C.WinDLL('kernel32',use_last_error=True)
    kernel.LocalFree.argtypes=[C.c_void_p];kernel.LocalFree.restype=C.c_void_p
    if protect:
        success=crypt.CryptProtectData(C.byref(source),'OrderFlow Accio connector',None,None,None,1,C.byref(target))
    else:success=crypt.CryptUnprotectData(C.byref(source),None,None,None,None,1,C.byref(target))
    if not success:raise ConnectorFault('CREDENTIAL_STORE_UNAVAILABLE')
    try:return C.string_at(target.data,target.size)
    finally:kernel.LocalFree(target.data)

def save_profile(path,profile):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    payload=json.dumps({'api_url':profile.api_url,'workspace_url':profile.workspace_url,'token':profile.token}).encode()
    encrypted=_crypt(payload,True);temporary=path.with_suffix('.tmp')
    with temporary.open('wb') as f:f.write(encrypted)
    temporary.replace(path)

def read_profile(path):
    path=Path(path)
    if not path.is_file():raise ConnectorFault('CREDENTIALS_UNAVAILABLE')
    try:
        if path.stat().st_size>16384:raise ValueError()
        return Profile(**json.loads(_crypt(path.read_bytes(),False)))
    except ConnectorFault:raise
    except Exception:raise ConnectorFault('CREDENTIAL_STORE_UNAVAILABLE') from None
