"""Server-only AGY proxy references; never return URLs in API projections."""


def proxies(cfg):
    net = cfg.get('network', {})
    result = {'': ('默认出口', '')}
    for name, entry in (net.get('proxies') or {}).items():
        url = entry.get('url') or ''
        if name != 'direct' and entry.get('type') == 'socks5' and url.startswith('socks5://'):
            if '@' not in name and '://' not in name:
                result['named:' + name] = (name, url)
    legacy = net.get('socks5') or {}
    if legacy.get('enabled') and (legacy.get('url') or '').startswith('socks5://'):
        result['legacy'] = ('全局 SOCKS5', legacy['url'])
    return result
