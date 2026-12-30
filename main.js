const { app, BrowserWindow, ipcMain, dialog, shell } = require("electron");
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const readline = require("readline");
const { promisify } = require("util");
const storage = require("electron-json-storage");
const kill = require("tree-kill");
const WebSocket = require("ws");

const srcDir = app.isPackaged
  ? path.join(process.resourcesPath, "app.asar.unpacked", "src")
  : path.join(__dirname, "src");
const exePath = path.join(srcDir, "bjtupythonstub.exe");
const pythonPath = path.join(srcDir, "login.py");
const readStorage = promisify(storage.get);
const writeStorage = promisify(storage.set);

let mainWindow = null;
let backend = null;

function createWindow() {
  for (const file of [exePath, pythonPath, path.join(srcDir, "bjtu_sso.py")]) {
    if (!fs.existsSync(file)) {
      dialog.showErrorBox("启动失败", `缺少文件：${file}`);
      app.quit();
      return;
    }
  }

  mainWindow = new BrowserWindow({
    width: 1680,
    height: 1080,
    icon: path.join(__dirname, "src/icon.ico"),
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      preload: path.join(__dirname, "preload.js"),
    },
  });
  mainWindow.loadFile("index.html");
  mainWindow.on("closed", () => {
    mainWindow = null;
    backend?.stop();
  });
}

app.on("ready", createWindow);
app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
app.on("activate", () => {
  if (mainWindow === null) createWindow();
});

function serverMessage(data) {
  mainWindow?.webContents.send("server-response", { command: "初始化", ...data });
}

function isReady() {
  return backend?.socket?.readyState === WebSocket.OPEN;
}

function startServer() {
  if (backend) return backend.ready;

  let child;
  try {
    child = spawn(exePath, [pythonPath], {
      windowsHide: true,
      stdio: ["ignore", "pipe", "ignore"],
    });
  } catch {
    serverMessage({ error: "无法启动脚本服务", disconnected: true });
    return false;
  }
  const server = {};
  backend = server;
  server.ready = new Promise((resolve) => {
    const timer = setTimeout(() => server.stop("脚本服务启动超时"), 30000);
    server.stop = (error) => {
      // 旧进程的退出事件可能晚于下一次启动。
      if (backend !== server) return;
      backend = null;
      clearTimeout(timer);
      server.socket?.terminate();
      if (child.pid && child.exitCode === null && child.signalCode === null) {
        kill(child.pid, "SIGTERM", (err) => {
          if (err) console.error("停止脚本服务失败", err);
        });
      }
      if (error) serverMessage({ error, disconnected: true });
      resolve(false);
    };

    child.once("error", () => server.stop("无法启动脚本服务"));
    child.once("exit", () => server.stop("脚本服务已退出"));
    if (!child.stdout) return server.stop("无法读取脚本服务端口");
    const lines = readline.createInterface({ input: child.stdout, crlfDelay: Infinity });
    lines.on("error", () => server.stop("无法读取脚本服务端口"));
    lines.on("line", (line) => {
      if (backend !== server || server.socket) return;
      const match = /^WS_PORT=(\d{1,5})$/.exec(line);
      if (!match) return;
      const port = Number(match[1]);
      if (!port || port > 65535) return server.stop("脚本服务端口无效");

      const socket = new WebSocket(`ws://127.0.0.1:${port}`);
      server.socket = socket;
      socket.once("open", () => {
        if (backend !== server) return;
        clearTimeout(timer);
        serverMessage({ std: "WebSocket 服务已就绪" });
        resolve(true);
      });
      socket.on("error", () => server.stop("脚本服务连接失败"));
      socket.once("close", () => server.stop("脚本服务连接已断开"));
      socket.on("message", (data) => {
        if (backend !== server) return;
        try {
          mainWindow?.webContents.send("login-response", JSON.parse(data.toString()));
        } catch {
          server.stop("脚本服务返回了无效消息");
        }
      });
    });
  });
  return server.ready;
}

ipcMain.handle("get-ws-status", isReady);
ipcMain.handle("start-server", startServer);
ipcMain.handle("stop-server", () => {
  backend?.stop();
  return false;
});

function sendCommand(data) {
  if (!isReady()) {
    serverMessage({ error: "请重新启动脚本服务", disconnected: true });
    return;
  }
  const server = backend;
  server.socket.send(JSON.stringify(data), (err) => {
    if (err) server.stop("无法向脚本服务发送消息");
  });
}

ipcMain.on("login-request", (event, data) => {
  sendCommand({ ...data, command: "login1" });
});
ipcMain.handle("stop-request", () => sendCommand({ command: "stop" }));

// 本地页面上的裸域名不能直接交给系统打开。仅打开固定首页，由浏览器处理重定向。
ipcMain.handle("open-tujian-website", () => shell.openExternal("http://www.ttshitu.com/"));

function courseConfig(data) {
  return {
    courseList: typeof data?.courseList === "string" ? data.courseList : "",
    courseType: ["required", "elective"].includes(data?.courseType) ? data.courseType : "",
    seniorCheck: data?.seniorCheck === true,
  };
}

ipcMain.handle("readConfig", async () => {
  try {
    return courseConfig(await readStorage("UserInfo"));
  } catch {
    // 存储库的解析异常可能含有旧配置中的明文密码。
    throw new Error("无法读取本地课程配置");
  }
});
ipcMain.handle("saveConfig", (event, data) => writeStorage("UserInfo", courseConfig(data)));
