import { reactive } from 'vue';
import { appUrl, errorMessage } from '../shared/api.js';
import { useAdminI18n } from '../shared/adminI18n.js';
const { tr } = useAdminI18n();
export const admin = reactive({
  user: null,
  ready: false,
  tab: 'access',
  toasts: [],
  confirm: null,
  fields: null,
  sessionUser: null,
});
let confirmation,
  fieldRequest,
  nextToast = 0;
export function notify(message, bad = false) {
  const id = ++nextToast;
  admin.toasts.push({ id, message, bad });
  admin.toasts = admin.toasts.slice(-3);
  setTimeout(() => {
    admin.toasts = admin.toasts.filter((t) => t.id !== id);
  }, 4500);
}
// XHR reports bytes sent by the browser. Only the final response confirms the OBS write.
function sendFile(method, url, file, onProgress) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open(method, url);
    request.setRequestHeader('Content-Type', 'application/octet-stream');
    request.upload.onprogress = (event) => onProgress?.(event.loaded);
    request.onload = () => {
      const body = request.status === 204 ? null : request.responseText;
      resolve(new Response(body, { status: request.status }));
    };
    request.onerror = () => reject(new Error(tr('上传连接中断，请先核对文件床中的对象。')));
    request.send(file);
  });
}
export async function api(method, path, body, onProgress) {
  const url = appUrl(path);
  const response =
    body instanceof Blob
      ? await sendFile(method, url, body, onProgress)
      : await fetch(url, {
          method,
          credentials: 'same-origin',
          headers: body ? { 'Content-Type': 'application/json' } : {},
          body: JSON.stringify(body),
        });
  if (response.status === 401) {
    admin.user = null;
    settleConfirm(false);
    settleFields(null);
  }
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(errorMessage(data.detail, response.status, tr));
  }
  return response.status === 204 ? null : response.json();
}
export async function run(action) {
  try {
    return await action();
  } catch (error) {
    notify(error.message, true);
    return false;
  }
}
export function confirm(title, text) {
  settleConfirm(false);
  admin.confirm = { title, text };
  return new Promise((resolve) => {
    confirmation = resolve;
  });
}
export function settleConfirm(value) {
  const resolve = confirmation;
  confirmation = null;
  admin.confirm = null;
  resolve?.(value);
}
export function ask(title, fields) {
  settleFields(null);
  admin.fields = {
    title,
    fields,
    value: Object.fromEntries(fields.map((f) => [f.name, f.value ?? ''])),
  };
  return new Promise((resolve) => {
    fieldRequest = resolve;
  });
}
export function settleFields(value) {
  const resolve = fieldRequest;
  fieldRequest = null;
  admin.fields = null;
  resolve?.(value);
}
export function sessionsFor(user) {
  admin.sessionUser = user;
  admin.tab = 'sessions';
}
