# coding=utf-8
import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List
from urllib.parse import urljoin, urlsplit

import requests
import websockets
from bs4 import BeautifulSoup

if __package__:
    from . import bjtu_sso
else:
    import bjtu_sso


POLL_INTERVAL_SECONDS = 2


class CourseError(Exception):
    """可以直接显示的选课错误。"""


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
    course_list: List[str]
    course_type: str

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CourseConfig":
        username = data.get("username", "").strip()
        password = data.get("password", "")
        if not username or not password:
            raise CourseError("请输入统一身份认证账号和密码。")
        login_only = data.get("loginOnly", False)
        if not isinstance(login_only, bool):
            raise CourseError("登录模式无效。")
        courses = [item.strip() for item in data.get("courseList", "").split(",")]
        if not login_only:
            if not all(courses) or data.get("courseType") not in ("required", "elective"):
                raise CourseError("请选择课程类型并填写有效的选课列表。")
            if not data.get("apiUsername", "").strip() or not data.get("apiPassword"):
                raise CourseError("请填写图鉴账号和密码。")
        return cls(
            username=username,
            password=password,
            login_only=login_only,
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
            f"待选课程：{', '.join(self.config.course_list)}",
        }

        # 处理已选课程
        finished_courses = []
        available_courses = []

        for course in courses:
            if course["id"] == "已选":
                finished_courses.append(re.sub(r"\s+", " ", course["name"].strip()))
            else:
                available_courses.append(course)

        if len(available_courses) == 0:
            yield {"command": "success", "std": "抢课完成"}
            return

        # 输出已选课程
        if finished_courses:
            yield {
                "command": "选课",
                "std": f"已选课程：{', '.join(finished_courses)}",
            }

        # 输出可选课程信息
        course_info = ""
        for course in available_courses:
            course_name = re.sub(r"\s+", " ", course["name"].strip())
            course_info += (
                f"{course['id']}, {course_name}, "
                f"{course['teacher']}, {course['number']}\n"
            )
        if course_info:
            yield {"command": "选课", "std": course_info}

        # 尝试选课
        for course in available_courses:
            if int(course["number"]) > 0:
                course_name = re.sub(r"\s+", " ", course["name"].strip())
                yield {
                    "command": "抢课",
                    "std": f"正在抢课，{course_name}, "
                    f"{course['teacher']}, {course['number']}",
                }

                # 提交选课
                async for result in self.submit_course(course["id"]):
                    yield result

    def get_available_courses(self) -> List[Dict[str, str]] | None:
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
        courses = []

        for row in tables[table_id].find_all("tr"):
            cols = row.find_all("td")
            if len(cols) <= teacher_column:
                continue

            checkbox = cols[0].find("input")
            if not checkbox:
                checkbox = cols[0].text.strip()
            else:
                checkbox = checkbox["value"]

            course = {
                "id": checkbox,
                "name": cols[name_column].text.strip().replace("\n", " "),
                "number": cols[number_column].text.strip(),
                "teacher": cols[teacher_column].text.strip(),
            }

            # 检查是否符合选课条件
            if self._check_course_valid(course):
                courses.append(course)

        return courses

    def _check_course_valid(self, course: Dict[str, str]) -> bool:
        """检查课程是否符合选课条件"""
        flag = False
        for key in self.config.course_list:
            if key in course["name"]:
                flag = True

            if (
                (not self.config.senior_check)
                and ("高级" in course["name"])
                and ("高级" not in key)
            ):
                return False

        if not flag:
            return False

        return True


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
                if not config.login_only:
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
