"""北京交通大学统一身份认证和本科教务系统登录。"""

import asyncio
import base64
import json
import re
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from gmalg import SM2
from gmalg.errors import GMError


MIS = "mis.bjtu.edu.cn"
SSO = "sso.bjtu.edu.cn"
AA = "aa.bjtu.edu.cn"
LOGIN_URL = f"https://{MIS}/auth/nsso/?next=/home/"
MODULE_URL = f"https://{MIS}/module/module/10/"
TIMEOUT = (8, 20)


class LoginError(Exception):
    """可直接展示给用户的错误，不包含网址、凭据或服务器返回的原文。"""


def _school_url(url, *hosts):
    try:
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname in hosts and parts.port in (None, 443):
            if parts.username is None and parts.password is None and "\\" not in url:
                return parts
    except ValueError:
        pass
    raise LoginError("学校登录地址异常，已停止请求。")


async def _request(session, url, *, data=None, headers=None):
    # 每次只调度一个请求，停止任务后不会继续跟随跳转或提交登录表单。
    for _ in range(12):
        _school_url(url, MIS, SSO, AA)
        response = await asyncio.to_thread(
            session.request, "GET" if data is None else "POST", url,
            data=data, headers=headers, timeout=TIMEOUT, allow_redirects=False,
        )
        if not response.is_redirect:
            if response.status_code >= 500:
                raise LoginError(f"学校服务暂时不可用（HTTP {response.status_code}）。")
            if 300 <= response.status_code < 400:
                raise LoginError("学校登录跳转地址缺失。")
            return response
        if data is not None and response.status_code in (307, 308):
            raise LoginError("统一身份认证要求重复提交密码，已停止请求。")
        url = urljoin(response.url, response.headers["Location"])
        data = headers = None
    raise LoginError("学校登录跳转次数过多，请稍后重试。")


def _scripts(doc):
    return "\n".join(tag.get_text() for tag in doc.select("script:not([src])"))


def _object(scripts, name):
    match = re.search(rf"\b(?:var|let|const)\s+{name}\s*=\s*", scripts)
    if match:
        try:
            value, _ = json.JSONDecoder().raw_decode(scripts, match.end())
        except ValueError:
            raise LoginError("无法解析统一身份认证页面配置。") from None
        if isinstance(value, dict):
            return value
    return {}


def _check_verification(scripts):
    error = _object(scripts, "error")
    detail = error.get("data")
    page = re.search(r"""\b(?:var|let|const)\s+pageName\s*=\s*["']([^"']+)["']""", scripts)
    if (
        str(error.get("code")) in ("41100", "41102")
        or (isinstance(detail, dict) and "captchaType" in detail)
        or (page and page[1] != "login")
    ):
        raise LoginError("学校要求额外验证，请先在学校官方登录页面完成验证后再试。")


def _encode_password(password, scripts):
    sm2 = _object(scripts, "ssoConfig").get("sm2")
    if not isinstance(sm2, dict) or not isinstance(sm2.get("enabled"), bool):
        raise LoginError("无法确认统一身份认证的密码加密配置，已停止登录。")
    if not sm2["enabled"]:
        return password
    try:
        key = base64.b64decode(sm2.get("publicKey", ""), validate=True)
        if len(key) != 65 or key[0] != 4 or not SM2().verify_pk(key):
            raise ValueError
        # gmalg 默认输出 C1C3C2。学校页面发送时省略未压缩点的 04 前缀。
        ciphertext = SM2(pk=key).encrypt(password.encode("utf-8"))
        return base64.b64encode(ciphertext[1:]).decode("ascii")
    except (ValueError, TypeError, GMError):
        raise LoginError("统一身份认证公钥无效或密码加密失败。") from None


def _login_form(page, username, password):
    _school_url(page.url, SSO)
    doc = BeautifulSoup(page.text, "html.parser")
    scripts = _scripts(doc)
    _check_verification(scripts)
    form = doc.select_one("form#loginForm")
    if not form or form.get("method", "").lower() != "post":
        raise LoginError("未找到统一身份认证登录表单。")
    action = urljoin(page.url, form.get("action", ""))
    if _school_url(action, SSO).path != "/sso/login":
        raise LoginError("统一身份认证表单提交地址异常。")

    fields = {}
    for item in form.select("input[name]"):
        kind = item.get("type", "").lower()
        if item.has_attr("disabled") or kind in ("reset", "button", "file"):
            continue
        if kind in ("checkbox", "radio") and not item.has_attr("checked"):
            continue
        fields[item["name"]] = item.get("value", "")
    if (
        not all(fields.get(k) for k in ("flowId", "client_id", "state"))
        or fields.get("response_type") != "code"
        or _school_url(fields.get("redirect_uri", ""), MIS).path != "/auth/ncallback/"
    ):
        raise LoginError("统一身份认证授权参数异常。")
    if not username.strip() or not password:
        raise LoginError("请输入统一身份认证账号和密码。")
    fields.update(
        username=username.strip(),
        password=_encode_password(password, scripts),
        loginType="username_password",
    )
    return action, fields


async def login_mis(session: requests.Session, username: str, password: str) -> str:
    """同一会话内完成 SSO，返回可供界面显示的姓名。"""
    page = await _request(session, LOGIN_URL)
    if _school_url(page.url, MIS, SSO).hostname == SSO:
        if not page.ok:
            _check_verification(_scripts(BeautifulSoup(page.text, "html.parser")))
            raise LoginError(f"无法打开统一身份认证页面（HTTP {page.status_code}）。")
        action, fields = await asyncio.to_thread(_login_form, page, username, password)
        page = await _request(
            session, action, data=fields,
            headers={"Origin": f"https://{SSO}", "Referer": page.url},
        )
        if _school_url(page.url, MIS, SSO).hostname == SSO:
            _check_verification(_scripts(BeautifulSoup(page.text, "html.parser")))
            raise LoginError("统一身份认证未通过，请检查账号、密码或账号状态。")

    if not page.ok or _school_url(page.url, MIS).path not in ("/home", "/home/"):
        raise LoginError("未能进入 MIS 首页，请重新登录。")
    doc = await asyncio.to_thread(BeautifulSoup, page.text, "html.parser")
    name = doc.select_one(".name_right > h3 > a")
    return name.get_text(strip=True).split("，")[0] if name else "同学"


async def login_aa(session: requests.Session) -> None:
    """继续使用 MIS 会话打开教务模块，验证最终落地页。"""
    page = await _request(session, MODULE_URL)
    if not page.ok or _school_url(page.url, MIS, AA).hostname != MIS:
        raise LoginError("无法打开 MIS 教务模块，请重新登录。")
    form = BeautifulSoup(page.text, "html.parser").select_one("form#redirect[action]")
    if not form:
        raise LoginError("MIS 未返回教务系统入口，请检查教务系统访问权限。")
    action = urljoin(page.url, form["action"])
    _school_url(action, AA)
    landing = await _request(session, action, headers={"Referer": MODULE_URL})
    if not landing.ok or _school_url(landing.url, AA).path.rstrip("/") != "/notice/item":
        raise LoginError("未能进入教务系统首页，请稍后重新登录。")
