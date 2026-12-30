# 北京交通大学自动选课工具

Windows 桌面客户端，使用 Electron、Vue 和 Python。登录流程参考 BJTUselfService 的 `MisSsoLogin.java` 和 `MisDataManager.aaLogin()`，支持新版统一身份认证、MIS 和本科教务系统。

## 使用方法

1. 启动程序，等待“WebSocket 服务已就绪”。如服务未启动，可点击“启动服务”。
2. 填写学校统一身份认证账号和密码，点击 **仅验证登录**。看到“教务系统登录成功”表示程序已进入教务首页。这一步不需要图鉴账号，不读取课程列表，也不提交选课。任务结束后会关闭本次会话。
3. 需要选课时，选择必修课或任选课，填写图鉴账号、密码和课程列表。多个课程关键词用英文逗号分隔，例如 `网球07, C102009B`。程序按表格中的课程名称做包含匹配，请核对关键词。
4. 可以在选课开放前点击 **开始**。登录成功后，如果页面还没有选课表格，程序会显示“等待选课”，每次检查后等待 2 秒再试。表格出现时立即处理本次返回的课程，有余量时尝试提交。等待表格期间不会调用图鉴。
5. 点击 **停止** 可结束等待或停止后续选课请求。已经发出的提交无法撤回，请以学校教务系统显示的结果为准。

图鉴用于原有的选课验证码识别。提交选课时，程序会将选课验证码图片及图鉴凭据发送给图鉴。余额查询仅在点击“获取余额”后进行。请勿把学校账号和密码填入图鉴栏。

## 登录问题

- 学校要求额外验证时，程序会停止。请在[学校官方入口](https://mis.bjtu.edu.cn/auth/nsso/?next=/home/)检查账号并完成验证后再试。客户端不会共享浏览器的登录状态，无法直接处理需要在同一会话完成的二次验证。
- 若能进入 MIS 但无法进入教务系统，请在学校门户检查本科教务系统的访问权限。若选课已开放但仍显示“等待选课”，请核对课程类型和页面内容。会话失效、无访问权限或网络请求失败时，程序会提示并停止，此时需重新点击“开始”。
- 如果 HTTPS 证书校验失败，请检查系统时间、网络环境和 Windows 证书库。
- 新版只保存选课偏好。旧版的 `UserInfo.json` 可能含有明文凭据。新版不会回填这些凭据，下次点击“开始”并成功保存偏好后会覆盖旧配置。

## Windows 源码运行

使用 Python 3.12、uv、Node.js 和 Yarn 1。在仓库根目录执行以下 PowerShell 命令。

```powershell
uv venv --python 3.12 .venv
uv pip install -r python/requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

Push-Location python
..\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean bjtupythonstub.spec
Copy-Item -LiteralPath dist\bjtupythonstub.exe -Destination ..\src\bjtupythonstub.exe
Pop-Location

yarn install --frozen-lockfile
yarn start
```

执行 `yarn dist --publish never` 生成 Windows x64 安装包，输出目录为 `dist`。

`src/bjtu_sso.py` 负责 SSO 表单、SM2 密码加密和教务系统跳转。`src/login.py` 负责选课和本地 WebSocket 消息。两个脚本都随安装包解包到 `resources/app.asar.unpacked/src`。本次更新引入了新的 Python 依赖及服务启动方式，升级旧版时请使用完整安装包或重新构建整个项目。

请遵守学校的选课规定，仅使用本人有权访问的账号。
