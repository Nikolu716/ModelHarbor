"""Resolve the network settings published for the Codex metadata process."""
import os


def _windows_proxy_settings() -> tuple[str, str]:
    """Read static proxy policy for the service, then its own Windows user."""
    import ctypes
    from ctypes import wintypes
    import winreg

    class ProxyInfo(ctypes.Structure):
        _fields_ = [("access_type", wintypes.DWORD), ("server", ctypes.c_void_p),
                    ("bypass", ctypes.c_void_p)]

    info = ProxyInfo()
    winhttp = ctypes.WinDLL("winhttp", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    get_proxy = winhttp.WinHttpGetDefaultProxyConfiguration
    get_proxy.argtypes, get_proxy.restype = [ctypes.POINTER(ProxyInfo)], wintypes.BOOL
    if get_proxy(ctypes.byref(info)):
        try:
            if info.access_type == 3 and info.server:  # WINHTTP_ACCESS_TYPE_NAMED_PROXY
                return ctypes.wstring_at(info.server), ctypes.wstring_at(info.bypass) if info.bypass else ""
        finally:
            free = ctypes.windll.kernel32.GlobalFree
            free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
            for address in (info.server, info.bypass):
                if address:
                    free(address)

    settings = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    hive = winreg.HKEY_CURRENT_USER
    try:
        policy = r"Software\Policies\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, policy) as key:
            if winreg.QueryValueEx(key, "ProxySettingsPerUser")[0] == 0:
                hive = winreg.HKEY_LOCAL_MACHINE
    except OSError:
        pass
    try:
        with winreg.OpenKey(hive, settings) as key:
            if winreg.QueryValueEx(key, "ProxyEnable")[0]:
                server = winreg.QueryValueEx(key, "ProxyServer")[0]
                try:
                    bypass = winreg.QueryValueEx(key, "ProxyOverride")[0]
                except OSError:
                    bypass = ""
                return server, bypass
    except OSError:
        pass
    return "", ""


def account_proxy_environment(environment: dict[str, str]) -> dict[str, str]:
    if os.name != "nt":
        return {}
    inherited = {key.upper(): value for key, value in environment.items() if key.lower().endswith("_proxy") and value}
    if "ALL_PROXY" in inherited or {"HTTP_PROXY", "HTTPS_PROXY"} <= inherited.keys():
        return {}
    server, bypass = _windows_proxy_settings()
    result = {}
    for item in server.replace(";", " ").split():
        protocol, sep, address = item.partition("=")
        if sep and "://" not in protocol:
            if protocol.lower() not in {"http", "https"}:
                continue
            names = [protocol.upper() + "_PROXY"]
        else:
            names, address = ["HTTP_PROXY", "HTTPS_PROXY"], item
        if address:
            for name in names:
                if name not in inherited:
                    result[name] = address if "://" in address else "http://" + address
    if result and bypass:
        exceptions = []
        for host in bypass.replace(";", " ").split():
            if host.casefold() == "<local>":
                exceptions.extend(("localhost", "127.0.0.1", "::1"))
            else:
                exceptions.append(host.removeprefix("*."))
        result["NO_PROXY"] = ",".join(filter(None, [inherited.get("NO_PROXY"), *exceptions]))
    return result
