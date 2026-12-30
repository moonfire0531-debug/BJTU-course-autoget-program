"""离线测试。只替换 HTTP 传输层，保留 requests 的表单编码和 Cookie 管理。"""

import asyncio
import base64
import json
import threading
import unittest
from http.client import HTTPMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch
from urllib.parse import parse_qs

import requests
from gmalg import SM2

from src import bjtu_sso as sso
from src.login import WebSocketServer


AUTHORIZE = "https://sso.bjtu.edu.cn/o/authorize/?flow=test"
CALLBACK = "https://mis.bjtu.edu.cn/auth/ncallback/"
HOME = "https://mis.bjtu.edu.cn/home/"
AA_ENTRY = "https://aa.bjtu.edu.cn/entry/?id=a&next=b"
AA_HOME = "https://aa.bjtu.edu.cn/notice/item/"
LOGIN = {"username": "student", "password": "演示密码+&", "loginOnly": True}
SELECT = {
    **LOGIN, "loginOnly": False, "apiUsername": "demo", "apiPassword": "图鉴演示密码",
    "courseType": "required", "courseList": "示例课",
}


def form(sm2, action="/sso/login", callback=CALLBACK):
    return f"""
    <script>var pageName = 'login'; var error = null;
    var ssoConfig = {json.dumps({"sm2": sm2})};</script>
    <form id="loginForm" method="post" action="{action}">
      <input name="flowId" value="test">
      <input name="client_id" value="mis">
      <input name="redirect_uri" value="{callback}">
      <input name="response_type" value="code">
      <input name="scope" value="a&amp;b">
      <input name="state" value="dynamic">
      <input name="excluded" disabled>
      <input name="unchecked" type="checkbox">
      <input name="checked" type="radio" checked value="yes">
      <input name="username"><input name="password">
    </form>"""


def reply(html="", *, location=None, status=200, cookie=None):
    response = requests.Response()
    response.status_code = 302 if location else status
    response.encoding = "utf-8"
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response._content = html.encode()
    response._content_consumed = True
    if location:
        response.headers["Location"] = location
    headers = HTTPMessage()
    if cookie:
        headers.add_header("Set-Cookie", f"{cookie}; Path=/; Secure")
    response.raw = Mock(_original_response=SimpleNamespace(msg=headers))
    return response


def mis_home():
    return reply('<div class="name_right"><h3><a>小明，您好</a></h3></div>')


def aa_module():
    return reply('<form action="/other"></form>'
                 '<form action="https://aa.bjtu.edu.cn/entry/?id=a&amp;next=b" id="redirect"></form>')


def logged_in():
    return (reply(location=HOME), mis_home(), aa_module(),
            reply(location=AA_HOME, cookie="aa=logged-in"), reply())


def course_page(kind, *, selected=False, remaining=0):
    return course_table(kind, (None if selected else "demo-id", "示例课", remaining))


def course_table(kind, *courses):
    prefix = "<table></table>" if kind == "required" else ""
    rows = []
    for course_id, name, remaining in courses:
        cell = "已选" if course_id is None else f'<input type="checkbox" value="{course_id}">'
        if kind == "required":
            columns = [cell, name, remaining, "", "", "", "老师"]
        else:
            columns = [cell, "课程编号", name, remaining, "", "", "老师"]
        cells = "".join(f"<td>{value}</td>" for value in columns)
        rows.append(f"<tr>{cells}</tr>")
    return reply(f"{prefix}<table>{''.join(rows)}</table>")


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def run_flow(self, data, *replies):
        self.sent = []
        responses = iter(replies)

        def send(request, **kwargs):
            self.sent.append(request)
            response = next(responses, None)
            if response is None:
                raise AssertionError("请求次数超出离线测试预期")
            response.request = request
            response.url = request.url
            return response

        socket = AsyncMock()
        with patch.object(requests.adapters.HTTPAdapter, "send", side_effect=send):
            await asyncio.wait_for(WebSocketServer().process_message(socket, data), timeout=5)

        events = [json.loads(call.args[0]) for call in socket.send.call_args_list]
        self.assertEqual(len(self.sent), len(replies))
        self.assertEqual(events[-1]["command"], "finished")
        self.assertEqual(sum(m["command"] == "finished" for m in events), 1)
        self.assertNotIn(LOGIN["password"], str(events))
        self.assertNotIn(SELECT["apiPassword"], str(events))
        return events

    async def run_selection(self, targets, kind, *pages):
        submitted = []

        async def submit(course_id):
            submitted.append(course_id)
            yield {"command": "抢课", "std": "模拟提交"}

        with (
            patch("src.login.asyncio.sleep"),
            patch("src.login.CourseGrabber.submit_course", side_effect=submit),
        ):
            events = await self.run_flow(
                {**SELECT, "courseList": targets, "courseType": kind}, *logged_in(), *pages,
            )
        self.assertEqual(events[-2]["command"], "success")
        self.assertTrue(all(request.method == "GET" for request in self.sent))
        return submitted, events

    async def test_course_codes_are_bound_to_their_own_sections(self):
        targets = "01,A124026B\n01,A124011B\n03,A124009B\n02,A124008B\n01,A124007B"
        wanted = [
            ("101", "A124026B:走进音乐剧 01", 1),
            ("102", "A124011B:示例甲 01", 1),
            ("103", "A124009B:示例乙 03", 1),
            ("104", "A124008B:示例丙 02", 1),
            ("105", "A124007B:示例丁 01", 1),
        ]
        other = [
            ("201", "A101029B:智慧高铁 01", 6),
            ("202", "A118006B:电磁空间安全 01", 25),
            ("203", "A126001B:科技文献检索 02", 37),
            ("204", "A124009B:示例乙 01", 3),
            ("205", "A124026B:走进音乐剧 03", 2),
            ("206", "A124007B:示例丁", 1),
            ("207", "A124026B1:另一门课 01", 2),
        ]
        selected = [(None, name, 0) for _, name, _ in wanted]
        for kind in ("required", "elective"):
            with self.subTest(kind=kind):
                submitted, events = await self.run_selection(
                    targets, kind, course_table(kind, *other, *wanted), course_table(kind, *selected),
                )
                self.assertCountEqual(submitted, [course_id for course_id, _, _ in wanted])
                for _, name, _ in other:
                    self.assertNotIn(f"{name},", str(events))

    async def test_blank_lines_and_full_width_comma_keep_section_binding(self):
        submitted, _ = await self.run_selection(
            "\r\n 01 ， A124026B \r\n\r\n", "elective",
            course_table("elective", ("301", "A124026B:走进音乐剧 02", 1),
                         ("302", "A124026B:走进音乐剧 01", 1)),
            course_table("elective", (None, "A124026B:走进音乐剧 01", 0)),
        )
        self.assertEqual(submitted, ["302"])

    async def test_full_code_and_title_choose_one_section_and_wait_for_missing_target(self):
        chosen = (None, "A124026B:走进音乐剧 01", 0)
        other_section = ("401", "A124026B:走进音乐剧 02", 1)
        submitted, _ = await self.run_selection(
            "A124026B, 科技文献检索", "required",
            course_table("required", chosen),
            course_table("required", other_section, chosen,
                         ("402", "A126002B:科技文献检索与写作 01", 1),
                         ("403", "A126001B:科技文献检索 01", 1),
                         ("404", "A126001B:科技文献检索 02", 1)),
            course_table("required", chosen, (None, "A126001B:科技文献检索 01", 0)),
        )
        self.assertEqual(submitted, ["403"])

    async def test_unbound_or_ambiguous_section_rejected_before_login(self):
        for targets in ("01", "01\nA124026B", "01,A124026B,A124009B", "01,,A124026B",
                        "01,A124026B,03,A124009B", "01,\nA124026B", "A124026B\n01,A124026B"):
            with self.subTest(targets=targets), patch.object(sso, "login_mis") as login:
                events = await self.run_flow({**SELECT, "courseList": targets})
                login.assert_not_awaited()
                self.assertIn("error", events[-2])

    async def test_preview_filters_same_as_selection_without_captcha_or_submit(self):
        data = {
            **LOGIN, "loginOnly": False, "previewOnly": True, "courseType": "elective",
            "courseList": "01,A124026B\n03,A124009B",
        }
        page = course_table(
            "elective", ("a", "A101029B:智慧高铁 01", 6),
            ("b", "A124026B:走进音乐剧 02", 10),
            ("c", "A124026B：<a>走进音乐剧</a><br>01", 3),
            ("d", "A124009B:另一个班 01", 5),
        )
        with patch.object(WebSocketServer, "select_courses") as select:
            events = await self.run_flow(data, *logged_in(), page)
        select.assert_not_awaited()
        self.assertEqual(events[-2]["command"], "预览匹配")
        result = events[-2]["std"]
        self.assertIn("走进音乐剧 01", result)
        self.assertIn("余量 3", result)
        self.assertIn("A124009B [03]　未匹配", result)
        self.assertNotIn("智慧高铁", result)
        self.assertNotIn("走进音乐剧 02", result)
        self.assertNotIn("另一个班", result)
        self.assertTrue(all(req.method == "GET" for req in self.sent))

    async def test_preview_without_table_does_not_poll(self):
        with patch("src.login.asyncio.sleep") as sleep:
            events = await self.run_flow({**SELECT, "previewOnly": True}, *logged_in(), reply())
        sleep.assert_not_awaited()
        self.assertIn("暂未找到选课表格", events[-2]["std"])

    async def test_name_with_section_requires_exact_title_and_section(self):
        submitted, _ = await self.run_selection(
            "网球07, C102009B", "required",
            course_table("required", ("1", "A123456B:网球 01", 1),
                         ("2", "A123457B:乒乓网球 07", 1),
                         ("3", "A123456B:网球 [07]", 1),
                         ("4", "C102009B:示例课程 05", 1)),
            course_table("required", (None, "A123456B:网球 [07]", 0),
                         (None, "C102009B:示例课程 05", 0)),
        )
        self.assertEqual(submitted, ["3", "4"])

    async def test_same_title_with_different_codes_stops_before_submission(self):
        with patch("src.login.CourseGrabber.submit_course") as submit:
            events = await self.run_flow(
                {**SELECT, "courseList": "示例课"}, *logged_in(),
                course_table("required", ("501", "A124026B:示例课 01", 1),
                             ("502", "A126001B:示例课 02", 1)),
            )
        submit.assert_not_called()
        self.assertIn("课程号", events[-2]["error"])

    async def test_skip_status_hidden_or_disabled_options_even_with_positive_seats(self):
        # 余量与控件状态可能不一致，只允许提交可选行自己的复选框值。
        rows = [
            "不可选",
            '<input type="hidden" value="601">',
            '<input type="checkbox" disabled value="602">',
            '<input type="hidden" value="603"><input type="checkbox" value="604">',
        ]
        table = "".join(
            f"<tr><td>{cell}</td><td>A124026B:走进音乐剧 {i:02}</td><td>1</td>"
            "<td></td><td></td><td></td><td>老师</td></tr>"
            for i, cell in enumerate(rows, 1)
        )
        submitted, _ = await self.run_selection(
            "A124026B", "required", reply(f"<table></table><table>{table}</table>"),
            course_table("required", (None, "A124026B:走进音乐剧 04", 0)),
        )
        self.assertEqual(submitted, ["604"])

    async def test_encrypted_login_to_aa_only(self):
        private_key, public_key = SM2().generate_keypair()
        html = form({"enabled": True, "publicKey": base64.b64encode(public_key).decode()})
        events = await self.run_flow(
            LOGIN,
            reply(location=AUTHORIZE, cookie="mis=first"),
            reply(html, cookie="sso=flow"),
            reply(location=CALLBACK + "?code=temporary"),
            reply(location="/home/", cookie="mis=second"),
            mis_home(), aa_module(), reply(location="/notice/item/"), reply(),
        )
        self.assertEqual([r.url for r in self.sent], [
            sso.LOGIN_URL, AUTHORIZE, "https://sso.bjtu.edu.cn/sso/login",
            CALLBACK + "?code=temporary", HOME, sso.MODULE_URL, AA_ENTRY, AA_HOME,
        ])
        post = self.sent[2]
        self.assertEqual(post.method, "POST")
        self.assertEqual(post.headers["Referer"], AUTHORIZE)
        self.assertEqual(post.headers["Origin"], "https://sso.bjtu.edu.cn")
        self.assertEqual(post.headers["Cookie"], "sso=flow")
        self.assertEqual(self.sent[3].headers["Cookie"], "mis=first")
        self.assertNotIn("Origin", self.sent[3].headers)
        self.assertEqual(self.sent[5].headers["Cookie"], "mis=second")
        self.assertEqual(self.sent[6].headers["Referer"], sso.MODULE_URL)
        fields = parse_qs(post.body)
        self.assertEqual(fields["flowId"], ["test"])
        self.assertEqual(fields["state"], ["dynamic"])
        self.assertEqual(fields["username"], ["student"])
        self.assertEqual(fields["loginType"], ["username_password"])
        self.assertEqual(fields["scope"], ["a&b"])
        self.assertEqual(fields["checked"], ["yes"])
        self.assertNotIn("excluded", fields)
        self.assertNotIn("unchecked", fields)
        wire = base64.b64decode(fields["password"][0])
        expected = LOGIN["password"].encode()
        self.assertEqual(len(wire), 96 + len(expected))
        self.assertEqual(SM2(sk=private_key).decrypt(b"\x04" + wire), expected)
        self.assertIn("小明", events[-2]["success"])

    async def test_existing_session_reaches_courses_with_aa_cookie(self):
        for kind in ("required", "elective"):
            with self.subTest(kind=kind):
                events = await self.run_flow(
                    {**SELECT, "courseType": kind}, *logged_in(), course_page(kind, selected=True),
                )
                self.assertEqual(self.sent[-1].headers["Cookie"], "aa=logged-in")
                self.assertIn("/course_selection/", self.sent[-1].url)
                self.assertEqual(events[-2]["command"], "success")

    async def test_wait_for_table_then_process_first_result_and_poll_full_course(self):
        for kind in ("required", "elective"):
            with self.subTest(kind=kind), patch("src.login.asyncio.sleep") as sleep:
                # 必修课页面可能先显示其他表格，第二个表格才是课程列表。
                waiting = "<table></table>" if kind == "required" else "<p>尚未开放</p>"
                events = await self.run_flow(
                    {**SELECT, "courseType": kind}, *logged_in(), reply(waiting), reply(waiting),
                    course_page(kind), course_page(kind, selected=True),
                )
                polls = self.sent[-4:]
                self.assertTrue(all(req.method == "GET" and req.url == polls[0].url
                                    and req.headers.get("Cookie") == "aa=logged-in" for req in polls))
                self.assertEqual(sleep.await_args_list, [call(2)] * 3)
                self.assertTrue(any("表格" in event.get("std", "") for event in events))
                self.assertTrue(any("demo-id" in event.get("std", "") for event in events))
                self.assertEqual(events[-2]["command"], "success")

    async def test_first_open_table_with_space_is_used_immediately(self):
        order = []

        async def submit(course_id):
            order.append(course_id)
            yield {"command": "抢课", "std": "模拟提交"}

        with (
            patch("src.login.asyncio.sleep", side_effect=order.append),
            patch("src.login.CourseGrabber.submit_course", side_effect=submit),
        ):
            events = await self.run_flow(
                SELECT, *logged_in(), reply(), course_page("required", remaining=1),
                course_page("required", selected=True),
            )
        self.assertEqual(order, [2, "demo-id", 2])
        self.assertEqual(events[-2]["command"], "success")

    async def test_stop_while_waiting_for_table(self):
        sleeping = asyncio.Event()

        async def wait_for_retry(delay):
            sleeping.set()
            await asyncio.Future()

        async def messages():
            yield json.dumps(SELECT)
            await sleeping.wait()
            yield '{"command":"stop"}'

        socket = AsyncMock()
        socket.__aiter__.side_effect = messages
        with (
            patch.object(sso, "login_mis", return_value="小明"),
            patch.object(sso, "login_aa"),
            patch.object(requests.adapters.HTTPAdapter, "send", return_value=reply()) as send,
            patch("src.login.asyncio.sleep", side_effect=wait_for_retry),
        ):
            await asyncio.wait_for(WebSocketServer().handle_connection(socket), timeout=3)
        send.assert_called_once()
        events = [json.loads(c.args[0]) for c in socket.send.call_args_list]
        self.assertEqual(events[-1], {"command": "finished", "std": "任务已停止"})
        self.assertFalse(any("error" in event for event in events))

    async def test_rejected_login_stops_before_selection(self):
        events = await self.run_flow(
            SELECT, reply(location=AUTHORIZE), reply(form({"enabled": False})),
            reply("<script>var error = {\"code\":41000};</script>", status=401),
        )
        self.assertEqual(parse_qs(self.sent[-1].body)["password"], [LOGIN["password"]])
        self.assertIn("未通过", events[-2]["error"])

    async def test_extra_verification_stops_without_retry(self):
        for script in ('var error={"code":41100};', 'var error={"code":"41102"};',
                       'var error={"data":{"captchaType":"image"}};', 'var pageName="mfa";'):
            with self.subTest(script=script):
                events = await self.run_flow(
                    SELECT, reply(location=AUTHORIZE), reply(f"<script>{script}</script>"),
                )
                self.assertIn("额外验证", events[-2]["error"])

    async def test_invalid_form_never_posts(self):
        config = {"enabled": False}
        for page in (
            form(config, action="https://example.org/sso/login"),
            form(config, action="http://sso.bjtu.edu.cn/sso/login"),
            form(config, callback="https://example.org/auth/ncallback/"),
            form(config).replace('name="state"', 'name="wrong"'),
            form({"enabled": "false"}), form({"enabled": True, "publicKey": "bad"}), form({}),
        ):
            with self.subTest(page=page):
                events = await self.run_flow(SELECT, reply(location=AUTHORIZE), reply(page))
                self.assertIn("error", events[-2])

    async def test_redirects_cannot_send_password_to_another_site(self):
        events = await self.run_flow(LOGIN, reply(location="https://example.org/"))
        self.assertIn("error", events[-2])
        redirect = reply(location=CALLBACK)
        redirect.status_code = 307
        events = await self.run_flow(
            LOGIN, reply(location=AUTHORIZE), reply(form({"enabled": False})), redirect,
        )
        self.assertIn("error", events[-2])

    async def test_no_success_if_aa_login_fails(self):
        events = await self.run_flow(
            SELECT, reply(location=HOME), mis_home(), aa_module(),
            reply(location="/login/"), reply(),
        )
        self.assertFalse(any("success" in event for event in events))
        self.assertIn("error", events[-2])

    async def test_errors_during_table_wait_stop_polling(self):
        for response in (reply(location=AUTHORIZE), reply(status=401), reply(status=403),
                         reply(form({})), reply(status=503)):
            with self.subTest(status=response.status_code), patch("src.login.asyncio.sleep") as sleep:
                events = await self.run_flow(SELECT, *logged_in(), reply(), response)
                sleep.assert_awaited_once_with(2)
                expected = "网络" if response.status_code == 503 else "登录"
                self.assertIn(expected, events[-2]["error"])

    async def test_network_failure_does_not_expose_callback(self):
        with patch.object(sso, "login_mis", side_effect=requests.Timeout("code=secret")):
            events = await self.run_flow(LOGIN)
        self.assertIn("网络", events[-2]["error"])
        self.assertNotIn("secret", str(events))

    async def test_stop_during_authorization_prevents_password_post(self):
        started, release = threading.Event(), threading.Event()
        calls = []

        def request(method, url, **kwargs):
            calls.append(method)
            started.set()
            release.wait(timeout=5)
            page = reply(form({"enabled": False}))
            page.url = AUTHORIZE
            return page

        async def messages():
            yield json.dumps(LOGIN)
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            yield '{"command":"stop"}'

        socket = AsyncMock()
        socket.__aiter__.side_effect = messages
        with patch.object(requests.Session, "request", side_effect=request):
            try:
                await WebSocketServer().handle_connection(socket)
            finally:
                release.set()
                await asyncio.get_running_loop().shutdown_default_executor()
        self.assertEqual(calls, ["GET"])
        last = json.loads(socket.send.call_args.args[0])
        self.assertEqual(last, {"command": "finished", "std": "任务已停止"})

    async def test_invalid_config_never_logs_in(self):
        for invalid in ({**LOGIN, "password": ""}, {**SELECT, "courseList": "示例课, "}):
            events = await self.run_flow(invalid)
            self.assertIn("error", events[-2])
