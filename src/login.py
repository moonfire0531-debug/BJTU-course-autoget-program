# coding=utf-8
import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, TypedDict
from urllib.parse import urljoin, urlsplit

import requests
import websockets
from bs4 import BeautifulSoup

if __package__:
    from . import bjtu_sso
else:
    import bjtu_sso


POLL_INTERVAL_SECONDS = 2
COURSE_CODE = re.compile(r"[A-Za-z]+[0-9][A-Za-z0-9]*")
SECTION = re.compile(r"[0-9]{2}")


class CourseError(Exception):
    """可以直接显示的选课错误。"""


@dataclass(frozen=True)
class CourseTarget:
    """一个选课目标。指定班号时，班号不能脱离课程独立匹配。"""

    key: str
    section: str = ""

    def __str__(self):
        return f"{self.key} [{self.section}]" if self.section else self.key

    def matches(self, code: str, title: str, section: str) -> bool:
        if self.section and self.section != section:
            return False
        if COURSE_CODE.fullmatch(self.key):
            return self.key == code
        return self.key == title


def parse_course_list(text: str) -> list[CourseTarget]:
    targets = []
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        parts = [" ".join(part.split()) for part in re.split("[,，]", line)]
        if len(parts) == 2 and SECTION.fullmatch(parts[0]) and COURSE_CODE.fullmatch(parts[1]):
            targets.append(CourseTarget(parts[1].upper(), parts[0]))
            continue
        for part in parts:
            if not part or not re.search(r"[A-Za-z\u4e00-\u9fff]", part):
                raise CourseError(
                    f"选课列表第 {line_no} 行格式错误。班号须与课程号写在同一行，例如 01,A124026B。"
                )
            if COURSE_CODE.fullmatch(part):
                targets.append(CourseTarget(part.upper()))
                continue
            # 兼容原先的“网球07”写法，仍要求完整课名和班号同时匹配。
            match = re.fullmatch(r"(.*\D)([0-9]{2})", part)
            if match:
                targets.append(CourseTarget(match[1].strip(), match[2]))
            else:
                targets.append(CourseTarget(part))
    if not targets:
        raise CourseError("请填写选课列表。")
    unrestricted = {t.key for t in targets if not t.section}
    for target in targets:
        if target.section and target.key in unrestricted:
            raise CourseError(f"“{target.key}”同时填写了指定班和不限班，请只保留一种。")
    return list(dict.fromkeys(targets))


def parse_course_label(label: str) -> tuple[str, str, str]:
    """从教务表格中的“课程号:课程名 01”提取独立字段。"""
    title = " ".join(label.split())
    code = section = ""
    parts = re.split(r"\s*[:：]\s*", title, maxsplit=1)
    if len(parts) == 2 and COURSE_CODE.fullmatch(parts[0]):
        code, title = parts[0].upper(), parts[1]
    suffix = re.search(r"(?:\s+([0-9]{2})|\s*\[\s*([0-9]{2})\s*\])$", title)
    if suffix:
        section = suffix[1] or suffix[2]
        title = title[:suffix.start()].strip()
    if not code and COURSE_CODE.fullmatch(title):
        code, title = title.upper(), ""
    return code, title, section


class CourseRow(TypedDict):
    id: str
    name: str
    number: str
    teacher: str
    targets: set[CourseTarget]


def base64_api(img, typeid, tujian_uname, tujian_pwd):
    data = {
        "username": tujian_uname,
        "password": tujian_pwd,
        "typeid": typeid,
        "image": base64.b64encode(img).decode(),
    }
    response = requests.post(
        "https://api.ttshitu.com/predict",
        json=data, timeout=bjtu_sso.TIMEOUT, allow_redirects=False,
    )
    response.raise_for_status()
    return response.json()


@dataclass(repr=False)
class CourseConfig:
    username: str
    password: str
    login_only: bool
    api_username: str
    api_password: str
    senior_check: bool
    course_list: list[CourseTarget]
    course_type: str
    preview_only: bool = False

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CourseConfig":
        username = data.get("username", "").strip()
        password = data.get("password", "")
        if not username or not password:
            raise CourseError("请输入统一身份认证账号和密码。")
        login_only = data.get("loginOnly", False)
        preview_only = data.get("previewOnly", False)
        if not isinstance(login_only, bool) or not isinstance(preview_only, bool) or (login_only and preview_only):
            raise CourseError("任务模式无效。")
        courses = []
        if not login_only:
            courses = parse_course_list(data.get("courseList", ""))
            if data.get("courseType") not in ("required", "elective"):
                raise CourseError("请选择课程类型并填写有效的选课列表。")
            if not preview_only and (not data.get("apiUsername", "").strip() or not data.get("apiPassword")):
                raise CourseError("请填写图鉴账号和密码。")
        return cls(
            username=username,
            password=password,
            login_only=login_only,
            preview_only=preview_only,
            api_username=data.get("apiUsername", ""),
            api_password=data.get("apiPassword", ""),
            senior_check=data.get("seniorCheck", False),
            course_list=courses,
            course_type=data.get("courseType", ""),
        )


class CourseGrabber:
    """抢课核心类"""

    BASE_HEADERS = {
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36",
    }
    SELECT_URL = "https://aa.bjtu.edu.cn/course_selection/courseselecttask/selects/"

    def __init__(self, config: CourseConfig):
        self.config = config
        self.session = requests.Session()
        self.session.headers.update(self.BASE_HEADERS)
        self.username = None

    async def login(self) -> AsyncIterator[Dict[str, str]]:
        yield {"command": "登录", "std": "正在登录统一身份认证系统…"}
        name = await bjtu_sso.login_mis(self.session, self.config.username, self.config.password)
        yield {"command": "登录", "std": "正在进入教务系统…"}
        await bjtu_sso.login_aa(self.session)
        self.username = name
        yield {"command": "登录", "success": f"{name}，教务系统登录成功。"}

    def _course_request(self, method, url, **kwargs):
        response = self.session.request(
            method, url, timeout=bjtu_sso.TIMEOUT, allow_redirects=False, **kwargs
        )
        if response.is_redirect:
            # 选课提交后可以重定向回列表，其余跳转不能当作“没有余课”。
            target = urlsplit(urljoin(url, response.headers["Location"]))
            if method == "POST" and target._replace(query="", fragment="").geturl() == self.SELECT_URL:
                return response
            raise CourseError("教务系统已跳转，请重新验证登录。")
        if response.status_code in (401, 403) or (
            "html" in response.headers.get("Content-Type", "").lower()
            and re.search(r"""<form\b[^>]*\bid=["']loginForm["']""", response.text, re.I)
        ):
            raise CourseError("教务会话失效或无访问权限，请重新登录。")
        response.raise_for_status()
        return response

    async def submit_course(self, course_id: str):
        """提交选课请求"""
        if self.config.login_only or self.config.preview_only:
            raise CourseError("当前模式禁止提交选课。")
        headers = {
            "accept": "*/*",
            "origin": "https://aa.bjtu.edu.cn",
            "referer": self.SELECT_URL,
            "x-requested-with": "XMLHttpRequest",
        }
        response = await asyncio.to_thread(
            self._course_request, "GET", "https://aa.bjtu.edu.cn/captcha/refresh/",
            headers=headers,
        )
        key = response.json()["key"]
        response = await asyncio.to_thread(
            self._course_request, "GET", f"https://aa.bjtu.edu.cn/captcha/image/{key}/",
            headers=headers,
        )
        img = response.content
        start_time = time.time()
        b64 = "data:image/png;base64," + base64.b64encode(img).decode()
        yield {
            "command": "captcha-image",
            "image": b64,
            "result": "正在识别...",
            "process_time": "",
        }
        result = await asyncio.to_thread(
            base64_api, img, 16, self.config.api_username, self.config.api_password
        )
        if not result["success"]:
            raise CourseError("图鉴识别失败，请检查图鉴账号和余额。")
        answer = result["data"]["result"]
        yield {
            "command": "captcha-image",
            "image": b64,
            "result": answer,
            "process_time": f"{round((time.time() - start_time) * 1000)}ms",
        }
        await asyncio.to_thread(
            self._course_request, "POST",
            "https://aa.bjtu.edu.cn/course_selection/courseselecttask/selects_action/?action=submit",
            data={"checkboxs": course_id, "hashkey": key, "answer": answer},
            headers=headers,
        )
        await asyncio.sleep(0.1)
        response = await asyncio.to_thread(self._course_request, "GET", self.SELECT_URL)
        messages = re.findall(r'message \+= "(.*)<br/>";', response.text)
        if messages:
            yield {"command": "抢课", "std": messages[0]}

    def preview_matches(self) -> str:
        """只查询一次，使用与正式选课相同的过滤条件。"""
        courses = self.get_available_courses()
        if courses is None:
            return "暂未找到选课表格，请在选课开放后重新预览。"
        lines = ["本次只预览，不会提交选课。"]
        for target in self.config.course_list:
            matches = [c for c in courses if target in c["targets"]]
            if not matches:
                lines.append(f"{target}　未匹配")
            for course in matches:
                status = f"余量 {course['number']}" if course["id"] else "不可选"
                if course["id"] == "已选":
                    status = "已选"
                lines.append(f"{target} → {course['name']}　{course['teacher']}　{status}")
        return "\n".join(lines)

    async def fetch_and_handle_data(self) -> AsyncIterator[Dict[str, Any]]:
        """获取并处理课程数据"""
        courses = await asyncio.to_thread(self.get_available_courses)
        if courses is None:
            yield {
                "command": "等待选课",
                "std": f"{time.strftime('%H:%M:%S')} 暂未找到选课表格，{POLL_INTERVAL_SECONDS} 秒后重试。",
            }
            return
        if not courses:
            yield {"command": "选课", "std": "已找到选课表格，暂无匹配的课程，稍后刷新。"}
            return

        # 生成状态信息
        yield {
            "command": "选课",
            "std": f"{self.username}, {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"待选课程：{'、'.join(map(str, self.config.course_list))}",
        }

        # 先核对整页的已选班次。未出现在本页的目标仍需等待。
        pending = set(self.config.course_list)
        finished_courses = [course for course in courses if course["id"] == "已选"]
        for course in finished_courses:
            pending.difference_update(course["targets"])
        if not pending:
            yield {"command": "success", "std": "抢课完成"}
            return

        # 输出已选课程
        if finished_courses:
            yield {
                "command": "选课",
                "std": f"已选课程：{', '.join(c['name'] for c in finished_courses)}",
            }

        available_courses = [c for c in courses if c["targets"] & pending]
        if not available_courses:
            yield {"command": "选课", "std": "尚未找到其余目标课程，稍后刷新。"}
            return
        yield {
            "command": "选课",
            "std": "\n".join(
                f"{c['id'] or '不可选'}, {c['name']}, {c['teacher']}, {c['number']}"
                for c in available_courses
            ),
        }

        # 同一个目标匹配多个班时，每轮只尝试一个有余量的班。
        for course in available_courses:
            matched = course["targets"] & pending
            if not matched or not course["id"] or int(course["number"]) <= 0:
                continue
            pending.difference_update(matched)
            yield {
                "command": "抢课",
                "std": f"正在抢课，{course['name']}, "
                f"{course['teacher']}, {course['number']}",
            }
            async for result in self.submit_course(course["id"]):
                yield result

    def get_available_courses(self) -> list[CourseRow] | None:
        """表格尚未出现时返回 None，表格中没有匹配课程时返回空列表。"""
        if self.config.course_type == "required":
            url = self.SELECT_URL
            table_id = 1
            name_column = 1
            number_column = 2
            teacher_column = 6
        elif self.config.course_type == "elective":
            url = "https://aa.bjtu.edu.cn/course_selection/courseselecttask/selects_action/?action=load&iframe=school&page=1&perpage=1000"
            table_id = 0
            name_column = 2
            number_column = 3
            teacher_column = 6
        else:
            raise CourseError("课程类型不正确")
        response = self._course_request("GET", url)
        soup = BeautifulSoup(response.text, "html.parser")

        tables = soup.find_all("table")
        if len(tables) <= table_id:
            return None
        courses: list[CourseRow] = []
        name_codes = {}

        for row in tables[table_id].find_all("tr"):
            cols = row.find_all("td", recursive=False)
            if len(cols) <= teacher_column:
                continue

            name = " ".join(cols[name_column].get_text(" ", strip=True).split())
            code, title, section = parse_course_label(name)
            targets = {
                target for target in self.config.course_list
                if target.matches(code, title, section)
                and (self.config.senior_check or "高级" not in title or "高级" in target.key)
            }
            if not targets:
                continue
            for target in targets:
                if target.key == title and name_codes.setdefault(target, code) != code:
                    raise CourseError(f"“{target}”对应多个课程号，请改用课程号指定。")

            # 只有本行的有效选项值可以提交，绝不把“无余量”等状态文字当作 ID。
            options = [
                item for item in cols[0].select("input[value]:not([disabled])")
                if item.get("type", "checkbox").lower() == "checkbox"
            ]
            course_id = options[0]["value"].strip() if len(options) == 1 else ""
            if cols[0].get_text(strip=True) == "已选":
                course_id = "已选"
            courses.append({
                "id": course_id,
                "name": name,
                "number": cols[number_column].text.strip(),
                "teacher": cols[teacher_column].text.strip(),
                "targets": targets,
            })

        return courses


class WebSocketServer:
    """每个连接最多执行一个任务，任务结束或中止后释放对应的登录会话。"""

    async def handle_connection(self, websocket):
        task = None
        try:
            async for message in websocket:
                data = json.loads(message)
                if data.get("command") == "stop":
                    if task and not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        await websocket.send(json.dumps({"command": "finished", "std": "任务已停止"}))
                elif not task or task.done():
                    task = asyncio.create_task(self.process_message(websocket, data))
        except websockets.ConnectionClosed:
            pass
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def process_message(self, websocket, input_data):
        try:
            config = CourseConfig.from_dict(input_data)
            grabber = CourseGrabber(config)
            with grabber.session:
                async for message in grabber.login():
                    await websocket.send(json.dumps(message))
                if config.preview_only:
                    preview = await asyncio.to_thread(grabber.preview_matches)
                    await websocket.send(json.dumps({"command": "预览匹配", "std": preview}))
                elif not config.login_only:
                    await self.select_courses(websocket, grabber)
        except (bjtu_sso.LoginError, CourseError) as exc:
            await websocket.send(json.dumps({"command": "error", "error": str(exc)}))
        except requests.exceptions.SSLError:
            await websocket.send(json.dumps({"command": "error", "error": "HTTPS 证书校验失败，请检查系统时间、网络和证书。"}))
        except requests.RequestException:
            # requests 异常可能包含授权回调地址，不直接发送到前端。
            await websocket.send(json.dumps({"command": "error", "error": "网络请求失败，请检查网络或服务状态。"}))
        except websockets.ConnectionClosed:
            return
        except Exception:
            await websocket.send(json.dumps({"command": "error", "error": "无法处理返回的数据，请检查页面是否发生变化。"}))
        await websocket.send(json.dumps({"command": "finished", "std": "任务结束"}))

    async def select_courses(self, websocket, grabber):
        while True:
            async for result in grabber.fetch_and_handle_data():
                await websocket.send(json.dumps(result))
                if result["command"] == "success":
                    return
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
