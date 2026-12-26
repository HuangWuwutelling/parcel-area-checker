// 与本地服务的通信：令牌处理、请求封装、带进度的上传
//
// 服务只监听 127.0.0.1，所有接口都要带启动时生成的令牌（请求头 X-App-Token）。
// 令牌由程序启动时放在网址的 ?t= 参数里，这里取出来存到本地，并把地址栏里的参数去掉。

const TOKEN_KEY = "dkcheck.token";

function readToken() {
  const fromUrl = new URLSearchParams(location.search).get("t");
  if (fromUrl) {
    try {
      localStorage.setItem(TOKEN_KEY, fromUrl);
    } catch (_) {
      /* 隐私模式下存不了，只在当前页面有效 */
    }
    history.replaceState(null, "", location.pathname);
    return fromUrl;
  }
  try {
    return localStorage.getItem(TOKEN_KEY) || "";
  } catch (_) {
    return "";
  }
}

export const token = readToken();

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** 发 JSON 请求。出错时抛 ApiError，message 是服务端给的中文说明。 */
export async function api(path, { method = "GET", json } = {}) {
  let response;
  try {
    response = await fetch(path, {
      method,
      cache: "no-store",
      headers: { "X-App-Token": token, ...(json ? { "Content-Type": "application/json" } : {}) },
      body: json ? JSON.stringify(json) : undefined,
    });
  } catch (_) {
    throw new ApiError("连不上本地服务，程序可能已经退出。请关闭这个窗口，重新双击“地块面积核对工具.exe”。", 0);
  }
  const type = response.headers.get("content-type") || "";
  let data = null;
  if (type.includes("json")) {
    data = await response.json().catch(() => null);
  } else {
    data = await response.text().catch(() => null);
  }
  if (!response.ok) {
    throw new ApiError((data && data.error) || `请求失败（HTTP ${response.status}）`, response.status);
  }
  return data;
}

/**
 * 上传文件。entries 是 [{path, file}]，path 是带目录的相对路径（保留文件夹结构）。
 * 用 XMLHttpRequest 是为了能显示上传进度。
 */
export function upload(path, entries, onProgress) {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    for (const entry of entries) {
      form.append("paths", entry.path);
      form.append("files", entry.file, entry.file.name);
    }
    const xhr = new XMLHttpRequest();
    xhr.open("POST", path);
    xhr.setRequestHeader("X-App-Token", token);
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && onProgress) onProgress(event.loaded / event.total);
    };
    xhr.onerror = () => reject(new ApiError("上传失败：连不上本地服务。请关闭这个窗口，重新双击“地块面积核对工具.exe”。", 0));
    xhr.onload = () => {
      let data = null;
      try {
        data = JSON.parse(xhr.responseText);
      } catch (_) {
        data = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(data);
      } else {
        reject(new ApiError((data && data.error) || `上传失败（HTTP ${xhr.status}）`, xhr.status));
      }
    };
    xhr.send(form);
  });
}

/** 浏览器下载结果文件的地址（下载请求没法带请求头，令牌放在地址参数里）。 */
export function exportDownloadUrl() {
  return `/api/export?t=${encodeURIComponent(token)}`;
}

/**
 * 页面关闭时告诉服务端；服务端等 60 秒，没有再打开就自动退出。
 * 这个通知不一定发得出去，所以页面开着时 app.js 还会定期访问接口，服务端据此判断页面还在不在。
 */
export function notifyPageClosed() {
  try {
    fetch("/api/page-closed", { method: "POST", keepalive: true, headers: { "X-App-Token": token } }).catch(() => {});
  } catch (_) {
    /* 页面正在关闭，发不出去也没关系：程序下次启动时会自己清理 */
  }
}
