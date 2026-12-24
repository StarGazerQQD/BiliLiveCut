from app.plugins.live_source import http_url


def trend_url(value: object) -> str | None:
    """保留合法来源的原始地址，无可用链接时仍允许展示文字。"""
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        return None
    try:
        return http_url(value)
    except ValueError:
        return None
