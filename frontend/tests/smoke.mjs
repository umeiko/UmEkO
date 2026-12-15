import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createRequire } from 'node:module';
import { mkdtemp, readFile, rm, mkdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { createServer } from 'node:net';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { startProxy } from './proxy.mjs';
import { checkRecordInspection } from './admin-inspection.mjs';
import { checkAgentDisclosure } from './agent-disclosure.mjs';
import { checkTemporaryWorkspace } from './temporary-workspace.mjs';
import { checkAgentModelSettings, checkAgentModelControls } from './agent-model-settings.mjs';
import { checkUserModelAccess } from './user-model-access.mjs';
import { checkToolAccess } from './tool-access.mjs';
import { checkSkillLayout } from './skill-layout.mjs';
import { checkAdminAutomation, checkAdminAutomationLayout } from './admin-automation.mjs';
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.UMEKO_PLAYWRIGHT || 'playwright');
const frontendRoot = fileURLToPath(new URL('../', import.meta.url));
const root = path.resolve(process.env.UMEKO_BACKEND_ROOT || path.join(frontendRoot, '..'));
const python = process.env.UMEKO_TEST_PYTHON || 'python';
const screenshotDir = process.env.UMEKO_UI_SCREENSHOTS;
const normalizedText = (text) => text.replaceAll('\r\n', '\n');
async function screenshot(page, name, prefix) {
  if (!screenshotDir) return;
  await mkdir(screenshotDir, { recursive: true });
  await page.locator('.toast').last().waitFor({ state: 'hidden' });
  await page.screenshot({
    animations: 'disabled',
    path: path.join(screenshotDir, name + (prefix ? '-prefix' : '') + '.png'),
  });
}
async function checkBrowserSettings(page, context, adminBase, prefix) {
  const api = adminBase + '/admin/v1/browser';
  const button = page.getByRole('button', { name: '无头浏览器' });
  const dialog = page.getByRole('dialog', { name: '无头浏览器' });
  await page.locator('#tab-server-files').click();
  await button.click();
  await dialog.locator('#browser-enabled').check();
  const save = async (expected) => {
    const response = page.waitForResponse((r) => r.url() === api && r.request().method() === 'PUT');
    await dialog.getByRole('button', { name: '保存', exact: true }).click();
    assert.equal((await response).status(), expected);
  };
  await dialog.locator('#browser-source').selectOption('local');
  await dialog.locator('#chrome-path').fill('../invalid');
  await save(400);
  await dialog.getByRole('alert').waitFor();
  await dialog.locator('#browser-source').selectOption('obs');
  await dialog.getByRole('button', { name: '浏览文件床' }).click();
  const picker = page.getByRole('dialog', { name: '文件床浏览与预览' });
  await picker.getByRole('button', { name: '打开目录 releases' }).click();
  await picker.getByRole('button', { name: '上传到文件床' }).click();
  const upload = page.getByRole('dialog', { name: '上传到文件床' });
  await upload.getByText('拖放文件到这里，或点击选择').waitFor();
  await upload.getByRole('button', { name: '取消' }).click();
  await picker.getByRole('button', { name: /chromium.zip/ }).click();
  await picker.getByRole('button', { name: '选择此内核' }).click();
  assert.equal(await dialog.locator('#browser-key').inputValue(), 'releases/chromium.zip');
  assert.deepEqual(Object.keys(JSON.parse(await dialog.locator('details pre').textContent())), [
    'releases/chromium.zip',
  ]);
  await save(200);
  await dialog.waitFor({ state: 'hidden' });
  await page.reload();
  await page.locator('#tab-server-files').click();
  await button.click();
  await dialog.locator('#browser-key').waitFor();
  assert.equal(await dialog.locator('#browser-enabled').isChecked(), true);
  assert.equal(await dialog.locator('#browser-key').inputValue(), 'releases/chromium.zip');
  await screenshot(page, 'admin-browser-runtime', prefix);
  await dialog.locator('#browser-source').selectOption('auto');
  if (process.env.UMEKO_TEST_BROWSER === '1') {
    const started = page.waitForResponse((r) => r.url() === api + '/probe');
    await dialog.getByRole('button', { name: '测试启动' }).click();
    const response = await started;
    assert.equal(response.status(), 202);
    const statusUrl = api + '/probe/' + (await response.json()).id;
    await dialog.getByText(/测试通过/).waitFor();
    assert.equal((await (await context.request.get(statusUrl)).json()).status, 'succeeded');
    assert.equal((await (await context.request.get(api)).json()).obs_key, 'releases/chromium.zip');
    await screenshot(page, 'admin-browser-probe', prefix);
  }
  await dialog.locator('#browser-enabled').uncheck();
  await save(200);
  await dialog.waitFor({ state: 'hidden' });
  assert.equal((await (await context.request.get(api)).json()).enabled, false);
  await page.getByRole('button', { name: '退出登录' }).click();
  await page.locator('#l-user').waitFor();
  assert.equal((await context.request.get(api)).status(), 401);
  assert.equal((await context.request.put(api, { data: { enabled: true } })).status(), 401);
  assert.equal(
    (await context.request.post(api + '/probe', { data: { enabled: true } })).status(),
    401,
  );
}
async function checkServerFiles(page, context, adminBase) {
  const api = adminBase + '/admin/v1/server-files';
  await page.locator('#tab-server-files').click();
  const panel = page.locator('#page-server-files');
  await panel.getByRole('button', { name: '上传到文件床' }).click();
  const upload = page.getByRole('dialog', { name: '上传到文件床' });
  await upload.getByText('文件床未配置').waitFor();
  assert.equal(await upload.locator('input[type=file]').count(), 0);
  await page.keyboard.press('Escape');
  await panel.getByRole('button', { name: '打开目录 releases' }).click();
  await panel.getByRole('button', { name: 'readme.txt', exact: true }).click();
  const destination = page.locator('#field-destination');
  for (const [button, name, operation] of [
    ['复制到', 'release-copy.txt', 'cp'],
    ['移动到', 'release-final.txt', 'mv'],
  ]) {
    await panel.getByRole('button', { name: button, exact: true }).click();
    await destination.fill('releases/' + name);
    const saved = page.waitForResponse((r) => r.url() === api + '/operation');
    await page.locator('button[form="fields-form"]').click();
    const response = await saved;
    assert.equal(response.status(), 204);
    assert.equal(response.request().postDataJSON().operation, operation);
    await panel.getByRole('button', { name, exact: true }).click();
  }
  const link = panel.getByRole('link', { name: '下载文件' });
  const href = new URL(await link.getAttribute('href'), adminBase + '/');
  assert.ok(href.href.startsWith(api + '/download?'));
  const downloaded = await context.request.get(href.href);
  assert.equal(await downloaded.text(), 'server file fixture');
  await panel.getByRole('button', { name: '上一级', exact: true }).click();
  await panel.getByRole('button', { name: '打开目录 releases' }).waitFor();
  return href.href;
}
async function checkFilebedPreview(page, context, adminBase, prefix) {
  const api = adminBase + '/admin/v1/server-files';
  await page.locator('#tab-server-files').click();
  const upload = page.getByRole('dialog', { name: '上传到文件床' });
  const key = upload.locator('input[type=text]');
  const submit = upload.getByRole('button', { name: '上传', exact: true });
  const close = upload.locator('.modal-footer').getByRole('button', { name: '关闭' });
  await page.getByRole('button', { name: '上传到文件床' }).click();
  const picker = page.waitForEvent('filechooser');
  await upload.getByText('拖放文件到这里，或点击选择').click();
  await (
    await picker
  ).setFiles({ name: 'fixture.txt', mimeType: 'text/plain', buffer: Buffer.from('test upload') });
  assert.equal(await key.inputValue(), 'releases/fixture.txt');
  await screenshot(page, 'admin-obs-upload', prefix);
  await key.fill('../fixture.txt');
  await submit.click();
  await upload.getByText('文件床对象路径无效').waitFor();
  await key.fill('browser-approved.json');
  await submit.click();
  await upload.getByText('该对象由文件床发布者维护').waitFor();
  await key.fill('releases/fixture.txt');
  const uploadUrl = api + '/obs/releases/fixture.txt';
  const uploaded = page.waitForResponse(
    (r) => r.url() === uploadUrl && r.request().method() === 'PUT',
  );
  await submit.click();
  const result = await uploaded;
  assert.equal(result.status(), 200);
  const receipt = await result.json();
  assert.equal(receipt.size, 11);
  await upload.getByText(receipt.sha256).waitFor();
  await upload.getByRole('button', { name: '复制摘要' }).click();
  await upload.getByText('已复制').waitFor();
  await screenshot(page, 'admin-obs-receipt', prefix);
  await close.click();
  await page.getByRole('button', { name: '从文件床拉取' }).click();
  const dialog = page.getByRole('dialog').filter({ hasText: '文件床浏览与预览' });
  await dialog.getByRole('button', { name: '打开目录 releases' }).click();
  await dialog.getByRole('button', { name: /fixture.txt/ }).click();
  assert.equal(await dialog.locator('pre').textContent(), 'test upload');
  await dialog.getByRole('button', { name: '上传到文件床' }).click();
  await upload.locator('.drop-zone').evaluate((zone) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(['second file'], 'release notes.txt'));
    zone.dispatchEvent(new DragEvent('drop', { dataTransfer, bubbles: true, cancelable: true }));
  });
  assert.equal(await key.inputValue(), 'releases/release notes.txt');
  await submit.click();
  await upload.getByText('releases/release notes.txt').waitFor();
  await close.click();
  await dialog.getByRole('button', { name: 'release notes.txt' }).waitFor();
  await dialog.getByText('second file', { exact: true }).waitFor();
  assert.equal(await dialog.locator('#obs-key').inputValue(), 'releases/release notes.txt');
  await dialog.getByRole('button', { name: /sample.png/ }).click();
  const sample = dialog.getByRole('img', { name: 'releases/sample.png' });
  await sample.waitFor();
  assert.equal(await sample.evaluate((image) => image.decode().then(() => image.naturalWidth)), 96);
  await dialog.getByRole('button', { name: /readme.html/ }).click();
  await dialog.locator('pre').waitFor();
  assert.equal(await dialog.locator('pre').textContent(), '<b>Release notes</b>\n');
  assert.equal(await dialog.locator('pre b').count(), 0);
  const before = await (await context.request.get(api)).json();
  assert.ok(!before.entries.some((item) => item.name === 'readme.html'));
  await screenshot(page, 'admin-obs-preview', prefix);
  const imported = page.waitForResponse((r) => r.url() === api + '/import-obs');
  await dialog.getByRole('button', { name: '拉取到当前目录' }).click();
  assert.equal((await imported).status(), 204);
  const panel = page.locator('#page-server-files');
  await panel.getByRole('button', { name: 'readme.html', exact: true }).waitFor();
  const known = new URL(api + '/obs/preview');
  known.searchParams.set('key', 'releases/readme.html');
  await page.route(api + '/obs?*', (route) =>
    route.fulfill({ status: 502, json: { detail: '文件床目录读取失败，请核对 OBS 列举权限' } }),
  );
  await page.getByRole('button', { name: '从文件床拉取' }).click();
  await dialog.getByRole('alert').waitFor();
  await dialog.locator('#obs-key').fill('releases/readme.html');
  await dialog.getByRole('button', { name: '预览', exact: true }).click();
  await dialog.locator('pre').waitFor();
  await dialog.getByRole('button', { name: '取消', exact: true }).click();
  await page.route(api + '?*', async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...(await response.json()), obs_upload: false } });
  });
  const refreshed = page.waitForResponse((r) => r.url().startsWith(api + '?'));
  await panel.getByRole('button', { name: '刷新', exact: true }).click();
  await refreshed;
  await panel.getByRole('button', { name: '上传到文件床' }).click();
  await upload.getByText('文件床上传未开启').waitFor();
  await upload.getByText('UMEKO_ADMIN_FILES_OBS_UPLOAD=true').waitFor();
  assert.equal(await upload.locator('input[type=file]').count(), 0);
  await close.click();
  await page.getByRole('button', { name: '退出登录' }).click();
  await page.locator('#l-user').waitFor();
  assert.equal((await context.request.get(known.href)).status(), 401);
  assert.equal(
    (await context.request.put(uploadUrl, { data: Buffer.from('ignored') })).status(),
    401,
  );
}
const freePort = () =>
  new Promise((resolve) => {
    const server = createServer();
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function ready(url, child) {
  for (let i = 0; i < 120; i++) {
    if (child.exitCode !== null) throw new Error('Fixture exited early');
    try {
      if ((await fetch(url)).ok) return;
    } catch {}
    await wait(100);
  }
  throw new Error('Fixture startup timed out');
}
async function centered(page, id) {
  const box = await page.locator(id).boundingBox(),
    size = page.viewportSize();
  assert.ok(Math.abs(box.x + box.width / 2 - size.width / 2) < 2);
  assert.ok(Math.abs(box.y + box.height / 2 - size.height / 2) < 2);
  assert.ok(box.width <= size.width - 31);
}
async function checkAdminLanguages(page, context, adminBase) {
  const language = page.locator('[data-language-select]');
  await language.selectOption('en');
  assert.equal(await page.locator('html').getAttribute('lang'), 'en');
  assert.equal(await page.title(), 'UMEKO · Console');
  for (const [tab, title] of [
    ['access', 'Service Access'],
    ['providers', 'Models & Providers'],
    ['dskills', 'Skill Library'],
    ['tools', 'Tools Management'],
    ['users', 'Users'],
    ['sessions', 'Sessions'],
    ['resources', 'Resources'],
  ]) {
    await page.locator('#tab-' + tab).click();
    assert.equal(await page.locator('.page-title h1').innerText(), title);
  }
  await page.getByText('Model Queues', { exact: true }).waitFor();
  await page.locator('#tab-providers').click();
  await page.locator('#pd-name').fill('Unsaved provider draft');
  await language.selectOption('zh-CN');
  assert.equal(await page.locator('#tab-providers').innerText(), '模型与供应商');
  assert.equal(await page.locator('#pd-name').inputValue(), 'Unsaved provider draft');
  await language.selectOption('en');
  assert.equal(await page.locator('#pd-name').inputValue(), 'Unsaved provider draft');
  await page.getByRole('button', { name: 'New provider', exact: true }).click();
  await page
    .locator('dialog[open] label[for=field-name]')
    .getByText('Name', { exact: true })
    .waitFor();
  assert.equal(
    await page.locator('#field-name').getAttribute('placeholder'),
    'For example: internal model service',
  );
  await page.locator('dialog[open]').getByRole('button', { name: 'Cancel', exact: true }).click();
  await page.getByRole('button', { name: 'About model concurrency', exact: true }).hover();
  await page
    .locator('.help-popover:popover-open')
    .filter({ hasText: 'Concurrency is counted per model' })
    .waitFor();
  await page.keyboard.press('Escape');
  const other = await context.newPage();
  await other.goto(adminBase + '/');
  assert.equal(await other.locator('html').getAttribute('lang'), 'en');
  await other.locator('[data-language-select]').selectOption('zh-CN');
  await page.locator('#tab-providers').getByText('模型与供应商', { exact: true }).waitFor();
  assert.equal(await page.locator('#pd-name').inputValue(), 'Unsaved provider draft');
  await other.locator('[data-language-select]').selectOption('en');
  await page.locator('#tab-providers').getByText('Models & Providers', { exact: true }).waitFor();
  await other.close();
  await page.reload();
  assert.equal(await language.inputValue(), 'en');
  await page.locator('#page-access').waitFor();
  await page.locator('#sa-create').click();
  assert.equal(await page.locator('#sa-feedback').innerText(), 'Enter a service account name');
  const accountUrl = adminBase + '/admin/v1/service-accounts';
  await page.route(accountUrl, (route) =>
    route.request().method() === 'POST'
      ? route.fulfill({
          status: 422,
          contentType: 'application/json',
          body: JSON.stringify({
            detail: [{ loc: ['body', 'name'], type: 'string_too_short', ctx: { min_length: 5 } }],
          }),
        })
      : route.continue(),
  );
  await page.locator('#sa-name').fill('demo');
  await page.locator('#sa-create').click();
  await page
    .locator('#sa-feedback')
    .getByText('Name needs at least 5 characters', { exact: true })
    .waitFor();
  await page.unroute(accountUrl);
  await page.locator('#agent-new').click();
  assert.equal(
    await page.locator('#agent-definition-name').getAttribute('placeholder'),
    'For example: My agent',
  );
  assert.equal(
    await page.locator('label[for=agent-definition-vision-model]').innerText(),
    'Default vision model',
  );
  const warning = page.locator('#public-url-warning .help-trigger');
  await page.locator('#agent-editor-tab-endpoints').click();
  assert.equal(await warning.innerText(), '!');
  await warning.hover();
  await page
    .locator('.help-popover:popover-open')
    .filter({ hasText: 'UMEKO_PUBLIC_URL is not configured' })
    .waitFor();
  await page.keyboard.press('Escape');
  await language.selectOption('zh-CN');
  await warning.focus();
  await page
    .locator('.help-popover:popover-open')
    .filter({ hasText: '未配置 UMEKO_PUBLIC_URL，是否已上线？' })
    .waitFor();
  await page.keyboard.press('Escape');
  await language.selectOption('en');
  await page
    .locator('#agent-definition-editor .modal-header')
    .getByRole('button', { name: 'Close', exact: true })
    .click();
  // Display logic follows the explicit server flag, including behind a proxy prefix.
  const agentsUrl = adminBase + '/admin/v1/agents';
  await page.route(agentsUrl, async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    await route.fulfill({ response, json: { ...data, public_url_configured: true } });
  });
  try {
    await page.reload();
    await page.locator('#agent-new').click();
    await page.locator('#agent-definition-editor[open]').waitFor();
    assert.equal(await page.locator('#public-url-warning').count(), 0);
    await page
      .locator('#agent-definition-editor .modal-header')
      .getByRole('button', { name: 'Close', exact: true })
      .click();
  } finally {
    await page.unroute(agentsUrl);
  }
  await page.locator('#tab-dskills').click();
  const pack = page
    .locator('.skill-pack')
    .filter({ has: page.locator('.pack-name').getByText('ui-skill', { exact: true }) });
  await pack.locator('.pack-button').click();
  await pack.locator('.skill-file-button').filter({ hasText: 'SKILL.md' }).click();
  await page
    .locator('.skill-metadata summary')
    .getByText('Skill metadata', { exact: true })
    .waitFor();
  await page
    .locator('.skill-document .copy-label')
    .getByText('Copy code', { exact: true })
    .waitFor();
  assert.ok(
    await page.locator('.skill-document strong').filter({ hasText: '检查已完成' }).isVisible(),
    'Skill content retains its original language',
  );
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
  await page.setViewportSize({ width: 1440, height: 1000 });
  await language.selectOption('zh-CN');
}
async function dropFiles(page, selector, files, { folder = false, hover = null } = {}) {
  const transfer = await page.evaluateHandle(
    ({ files }) => {
      const data = new DataTransfer();
      for (const { name, content } of files) data.items.add(new File([content], name));
      return data;
    },
    { files, folder },
  );
  try {
    await page.locator(selector).dispatchEvent('dragenter', { dataTransfer: transfer });
    await page.locator(selector).dispatchEvent('dragover', { dataTransfer: transfer });
    if (hover) await hover();
    if (folder) {
      // OS folder entries cannot be created by File(); simulate their directory metadata.
      await page.locator(selector).evaluate((node, data) => {
        const event = new DragEvent('drop', { bubbles: true, cancelable: true });
        Object.defineProperty(event, 'dataTransfer', {
          value: {
            types: ['Files'],
            files: data.files,
            items: [{ webkitGetAsEntry: () => ({ isDirectory: true }) }],
          },
        });
        node.dispatchEvent(event);
      }, transfer);
    } else await page.locator(selector).dispatchEvent('drop', { dataTransfer: transfer });
  } finally {
    await transfer.dispose();
  }
}

async function treeSelectionWorkflow(page, context, publicBase, originalSid, prefix) {
  await page.locator('#new-session').click();
  await page.locator('#new-session:enabled').waitFor();
  const sid = await page.evaluate(() => localStorage.getItem('umeko:last-session'));
  const base = publicBase + `/v1/sessions/${sid}/workspace`;
  const row = (path) => page.locator(`.tree-file[data-path="${path}"]`);
  const folder = (path) => page.locator(`summary[data-path="${path}"]`);
  const selected = () =>
    page
      .locator('#file-tree [aria-selected=true]')
      .evaluateAll((nodes) => nodes.map((node) => node.dataset.path));
  const menu = page.locator('#file-context-menu');
  const action = (name) => menu.locator(`[data-file-action="${name}"]`);
  const dialogs = [];
  const onDialog = async (dialog) => {
    dialogs.push(dialog.message());
    await dialog.accept();
  };
  page.on('dialog', onDialog);
  let otherSid;
  try {
    for (const directory of ['workspace/dest', 'workspace/folder']) {
      assert.equal(
        (
          await context.request.post(base + '/entries', {
            data: { path: directory, type: 'directory' },
          })
        ).status(),
        201,
      );
    }
    for (const file of [
      'workspace/a.txt',
      'workspace/b.txt',
      'workspace/c.txt',
      'workspace/folder/child.txt',
    ]) {
      const at = file.lastIndexOf('/');
      assert.equal(
        (
          await context.request.post(
            base +
              `/files?path=${encodeURIComponent(file.slice(0, at))}&filename=${encodeURIComponent(file.slice(at + 1))}`,
            { data: Buffer.from('fixture: ' + file) },
          )
        ).status(),
        201,
      );
    }
    await page.locator('#refresh-tree').click();
    await row('workspace/c.txt').waitFor();
    const treeTop = (await page.locator('#file-tree').boundingBox()).y;
    await row('workspace/a.txt').click();
    await row('workspace/c.txt').click({ modifiers: ['Shift'] });
    assert.deepEqual(await selected(), ['workspace/a.txt', 'workspace/b.txt', 'workspace/c.txt']);
    await row('workspace/b.txt').click({ modifiers: ['Shift'] });
    assert.deepEqual(await selected(), ['workspace/a.txt', 'workspace/b.txt']);
    await row('workspace/c.txt').click({ modifiers: ['Control'] });
    await row('workspace/b.txt').click({ modifiers: ['Control'] });
    assert.deepEqual(await selected(), ['workspace/a.txt', 'workspace/c.txt']);
    await row('workspace/b.txt').click({ modifiers: ['Control', 'Shift'] });
    assert.equal((await selected()).length, 3);
    assert.equal(await page.locator('.tree-sel-bar').count(), 0);
    assert.equal(
      (await page.locator('#file-tree').boundingBox()).y,
      treeTop,
      'Selection does not add a panel or shift the tree',
    );
    await row('workspace/c.txt').click({ button: 'right' });
    assert.equal((await selected()).length, 3);
    assert.match(await menu.locator('.file-menu-selection').innerText(), /3/);
    for (const item of ['rename', 'new-file', 'download', 'extract'])
      assert.ok(await action(item).isHidden());
    assert.ok(await action('copy').isEnabled());
    assert.ok(await action('attach').isVisible());
    await screenshot(page, 'tree-multi-selection', prefix);
    await page.keyboard.press('Escape');
    assert.equal((await selected()).length, 3, 'Escape closes the menu without clearing selection');
    await folder('workspace/dest').click({ button: 'right' });
    assert.deepEqual(await selected(), ['workspace/dest']);
    assert.equal(
      await folder('workspace/dest').evaluate((node) => node.parentElement.open),
      false,
      'Right click does not expand a directory',
    );
    await page.keyboard.press('Escape');

    // All selected files are attached from the same menu, without a separate multi-select bar.
    await row('workspace/a.txt').click();
    await row('workspace/c.txt').click({ modifiers: ['Control'] });
    await row('workspace/c.txt').click({ button: 'right' });
    await action('attach').click();
    await page.locator('#attachments .chip-name').getByText('c.txt', { exact: true }).waitFor();
    assert.equal(await page.locator('#attachments .chip-name').count(), 2);
    await page.waitForFunction(() => document.activeElement === document.querySelector('#prompt'));
    await row('workspace/a.txt').click();
    await row('workspace/c.txt').click({ modifiers: ['Control'] });
    await page.keyboard.press('Control+c');
    await folder('workspace/dest').click({ button: 'right' });
    await action('paste').click();
    await row('workspace/dest/c.txt').waitFor();
    for (const name of ['a', 'c'])
      assert.equal(
        await (await context.request.get(base + `/files/raw/workspace/dest/${name}.txt`)).text(),
        `fixture: workspace/${name}.txt`,
      );

    // Keyboard paste on a file uses its parent; same-folder copies become new files.
    await row('workspace/dest/a.txt').click();
    await row('workspace/dest/c.txt').click({ modifiers: ['Control'] });
    await page.keyboard.press('Control+c');
    await page.keyboard.press('Control+v');
    await row('workspace/dest/c_copy.txt').waitFor();
    assert.equal(
      await (await context.request.get(base + '/files/raw/workspace/dest/a_copy.txt')).text(),
      'fixture: workspace/a.txt',
    );
    await row('workspace/dest/a_copy.txt').click();
    await row('workspace/dest/c_copy.txt').click({ modifiers: ['Control'] });
    await page.keyboard.press('Control+x');
    assert.equal(await page.locator('.tree-file.clipboard-cut').count(), 2);
    await folder('generate').click({ button: 'right' });
    await action('paste').click();
    await row('generate/c_copy.txt').waitFor();
    assert.equal(
      (await context.request.get(base + '/files/raw/workspace/dest/a_copy.txt')).status(),
      404,
    );
    assert.equal(await page.locator('.clipboard-cut').count(), 0);

    // Rename a cut file: clipboard paths and keyboard focus follow the new name.
    await row('generate/a_copy.txt').click();
    await page.keyboard.press('Control+x');
    await page.keyboard.press('F2');
    await page.locator('#file-entry-dialog[open]').waitFor();
    await page.locator('#file-entry-name').fill('a_renamed.txt');
    await page.locator('#file-entry-form button[type=submit]').click();
    await page.locator('#file-entry-dialog').waitFor({ state: 'hidden' });
    await page.waitForFunction(() =>
      document.activeElement?.matches('.tree-file[data-path="generate/a_renamed.txt"]'),
    );
    await folder('workspace/dest').click({ button: 'right' });
    await action('paste').click();
    await row('workspace/dest/a_renamed.txt').waitFor();
    assert.equal(
      (await context.request.get(base + '/files/raw/generate/a_renamed.txt')).status(),
      404,
    );

    // A parent and its child are a single copy/delete operation, with one confirmation.
    await folder('workspace/folder').click();
    await row('workspace/folder/child.txt').click({ modifiers: ['Control'] });
    await row('workspace/folder/child.txt').click({ button: 'right' });
    assert.ok(
      await action('attach').isHidden(),
      'Directories are not silently treated as attachments',
    );
    await action('copy').click();
    await folder('workspace/dest').click({ button: 'right' });
    await action('paste').click();
    await folder('workspace/dest/folder').waitFor();
    await folder('workspace/dest/folder').click();
    await row('workspace/dest/folder/child.txt').click({ modifiers: ['Control'] });
    const before = dialogs.length;
    await page.keyboard.press('Delete');
    await folder('workspace/dest/folder').waitFor({ state: 'detached' });
    assert.equal(dialogs.length, before + 1);
    assert.equal(
      (await context.request.get(base + '/files/raw/workspace/dest/folder/child.txt')).status(),
      404,
    );

    // Keyboard ranges exclude folded children, and modifier keys preserve the normal editor behavior.
    await folder('workspace/folder').click(); // Fold it without losing a visible row.
    await row('workspace/a.txt').click();
    await page.keyboard.press('Shift+ArrowDown');
    assert.deepEqual(await selected(), ['workspace/a.txt', 'workspace/b.txt']);
    await page.keyboard.press('Shift+F10');
    assert.ok(await menu.isVisible());
    await page.keyboard.press('Escape');
    assert.equal((await selected()).length, 2);
    await page.locator('#prompt').focus();
    await page.keyboard.press('Escape');
    assert.equal(
      (await selected()).length,
      2,
      'Typing in the composer does not clear tree selection',
    );

    await row('workspace/a.txt').focus();
    await page.keyboard.press('Control+a');
    const all = await selected();
    assert.ok(all.length > 3 && all.every((path) => path.includes('/')));
    assert.ok(!all.includes('workspace/folder/child.txt'), 'Select all only includes visible rows');
    const box = await page.locator('#file-tree').boundingBox();
    await page.locator('#file-tree').click({ position: { x: box.width - 5, y: box.height - 5 } });
    assert.equal((await selected()).length, 0);
    await page.keyboard.press('ArrowDown');
    assert.deepEqual(await selected(), ['workspace']);
    const confirms = dialogs.length;
    await page.keyboard.press('Delete');
    assert.equal(dialogs.length, confirms, 'The protected workspace root cannot be deleted');

    // Drag a group: the drop acts on both selected paths, not only the drag origin.
    await row('workspace/a.txt').click();
    await row('workspace/c.txt').click({ modifiers: ['Control'] });
    const drag = await page.evaluateHandle(() => new DataTransfer());
    try {
      await row('workspace/a.txt').dispatchEvent('dragstart', { dataTransfer: drag });
      const payload = await drag.evaluate((data) =>
        JSON.parse(data.getData('application/x-umeko-paths')),
      );
      assert.deepEqual(payload.paths, ['workspace/a.txt', 'workspace/c.txt']);
      await folder('attachments').dispatchEvent('drop', { dataTransfer: drag, ctrlKey: true });
      await row('attachments/c.txt').waitFor();
      assert.equal((await context.request.get(base + '/files/raw/workspace/a.txt')).status(), 200);
    } finally {
      await drag.dispose();
    }

    // Partial failures retain the failed selection, and do not hide the successful delete.
    const entriesUrl = base + '/entries?*';
    await page.route(entriesUrl, (route) =>
      new URL(route.request().url()).searchParams.get('path') === 'workspace/a.txt'
        ? route.fulfill({ status: 403, json: { detail: 'Fixture delete failure' } })
        : route.continue(),
    );
    try {
      await row('workspace/a.txt').click();
      await row('workspace/c.txt').click({ modifiers: ['Control'] });
      await page.keyboard.press('Delete');
      await row('workspace/c.txt').waitFor({ state: 'detached' });
      assert.deepEqual(await selected(), ['workspace/a.txt']);
      await page.locator('#status').filter({ hasText: 'Fixture delete failure' }).waitFor();
    } finally {
      await page.unroute(entriesUrl);
    }

    // Switching during a queued batch pins every request to the original session.
    await row('workspace/a.txt').click();
    await row('workspace/b.txt').click({ modifiers: ['Control'] });
    await page.keyboard.press('Control+c');
    let release;
    let sawTransfer;
    const held = new Promise((resolve) => {
      release = resolve;
    });
    const started = new Promise((resolve) => {
      sawTransfer = resolve;
    });
    const transfers = [];
    const transferUrl = base + '/transfer';
    await page.route(transferUrl, async (route) => {
      transfers.push(route.request().postDataJSON().source);
      if (transfers.length === 1) {
        sawTransfer();
        await held;
      }
      await route.continue();
    });
    try {
      await folder('generate').click({ button: 'right' });
      await action('paste').click();
      await Promise.race([
        started,
        wait(10000).then(() => {
          throw new Error('Batch paste did not start');
        }),
      ]);
      await page.locator('#new-session').click();
      await page.locator('#new-session:enabled').waitFor();
      otherSid = await page.evaluate(() => localStorage.getItem('umeko:last-session'));
      assert.notEqual(otherSid, sid);
      assert.equal((await selected()).length, 0);
      await folder('workspace').click({ button: 'right' });
      assert.ok(await action('paste').isDisabled(), 'The file clipboard never crosses sessions');
      await page.keyboard.press('Escape');
      release();
      for (
        let i = 0;
        i < 50 && (await context.request.get(base + '/files/raw/generate/b.txt')).status() !== 200;
        i++
      )
        await wait(50);
      assert.deepEqual(transfers, ['workspace/a.txt', 'workspace/b.txt']);
      assert.equal(
        (
          await context.request.get(
            publicBase + `/v1/sessions/${otherSid}/workspace/files/raw/generate/b.txt`,
          )
        ).status(),
        404,
      );
    } finally {
      release();
      await page.unroute(transferUrl);
    }
  } finally {
    page.off('dialog', onDialog);
    await page.locator(`.session-tab[data-session-id="${originalSid}"]`).click();
    await page.waitForFunction(
      (id) => localStorage.getItem('umeko:last-session') === id,
      originalSid,
    );
    await page.locator('#status-dot.ready').waitFor();
    for (const id of [sid, otherSid].filter(Boolean))
      await context.request.delete(publicBase + '/v1/sessions/' + id);
    // API cleanup must also remove the fixture's tabs before subsequent browser workflows.
    await page.reload();
    await page.locator('#status-dot.ready').waitFor();
  }
}

async function workspaceDrops(page, context, publicBase, sid, prefix) {
  const base = publicBase + `/v1/sessions/${sid}/workspace`;
  const feedback = page.locator('#workspace-upload-feedback');
  const row = (filePath) => `.tree-file[data-path="${filePath}"]`;
  const folder = (dir) => `summary[data-path="${dir}"]`;
  const completed = () => page.locator('#workspace-upload-feedback[data-state=success]').waitFor();
  for (const dir of ['workspace', 'attachments', 'generate']) {
    const name = `desktop-${dir}.txt`,
      content = `Windows drag to ${dir}\nSecond line`;
    await dropFiles(page, folder(dir), [{ name, content }], {
      hover: async () => {
        assert.ok(await page.locator(folder(dir) + '.drag-target').isVisible());
        assert.match(await page.locator('.drop-hint').innerText(), new RegExp(dir));
        assert.ok(await page.locator('.drop-hint').isVisible());
      },
    });
    await completed();
    await page.locator(row(`${dir}/${name}`)).waitFor();
    assert.equal(
      await (await context.request.get(base + `/files/raw/${dir}/${name}`)).text(),
      content,
    );
    assert.equal(await page.locator('.drag-target, .drag-over').count(), 0);
    assert.match(await page.locator('#workspace-upload-summary').innerText(), new RegExp(dir));
  }
  // The parent directory also handles drops on its existing file rows.
  await dropFiles(page, row('attachments/desktop-attachments.txt'), [
    { name: 'desktop-attachments.txt', content: 'second version' },
  ]);
  await completed();
  await page.locator(row('attachments/desktop-attachments_1.txt')).waitFor();
  assert.match(
    await page.locator('#workspace-upload-details').innerText(),
    /desktop-attachments_1.txt/,
  );
  assert.match(
    await (
      await context.request.get(base + '/files/raw/attachments/desktop-attachments.txt')
    ).text(),
    /Windows drag/,
  );
  await page.locator(folder('generate/reports')).evaluate((node) => {
    node.parentElement.open = false;
  });
  await dropFiles(page, folder('generate/reports'), [
    { name: 'nested-desktop.txt', content: 'nested content' },
  ]);
  await completed();
  await page.locator(row('generate/reports/nested-desktop.txt')).waitFor();
  assert.ok(
    await page.locator(folder('generate/reports')).evaluate((node) => node.parentElement.open),
  );
  await dropFiles(page, '#file-tree', [{ name: 'blank-area.txt', content: 'default workspace' }]);
  await completed();
  await page.locator(row('workspace/blank-area.txt')).waitFor();
  await screenshot(page, 'workspace-upload-success', prefix);
  // Empty files are rejected by the real API. Other files in the batch must still save.
  await dropFiles(page, folder('generate'), [
    { name: 'empty.txt', content: '' },
    { name: 'valid.txt', content: 'keep going' },
  ]);
  await page.locator('#workspace-upload-feedback[data-state=error]').waitFor();
  await page.locator(row('generate/valid.txt')).waitFor();
  assert.match(await page.locator('#workspace-upload-summary').innerText(), /1.*1/);
  assert.match(
    await page.locator('#workspace-upload-details').innerText(),
    /empty.txt.*文件内容不能为空/,
  );
  assert.equal(
    await page
      .locator('#workspace-upload-details')
      .evaluate((node) => getComputedStyle(node).fontSize),
    '14px',
  );
  await screenshot(page, 'workspace-upload-error', prefix);
  await dropFiles(page, folder('attachments'), [{ name: 'folder', content: '' }], { folder: true });
  assert.match(
    await page.locator('#workspace-upload-details').innerText(),
    prefix ? /Folder drops/ : /整个文件夹/,
  );
  // A browser drag whose protected file list is empty must produce visible feedback.
  await page.locator(folder('attachments')).evaluate((node) => {
    const event = new DragEvent('drop', { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'dataTransfer', {
      value: { types: ['Files'], files: [], items: [] },
    });
    node.dispatchEvent(event);
  });
  assert.match(
    await page.locator('#workspace-upload-details').innerText(),
    prefix ? /No files received/ : /没有读取到文件/,
  );
  await page.locator('#workspace-upload-dismiss').click();
  assert.ok(await feedback.isHidden());
  // Keep internal moves working with the same directory drop handlers.
  const internal = await page.evaluateHandle(() => {
    const data = new DataTransfer();
    data.setData('application/x-flowchart-path', 'workspace/blank-area.txt');
    return data;
  });
  await page.locator(folder('generate')).dispatchEvent('drop', { dataTransfer: internal });
  await internal.dispose();
  await page.locator(row('generate/blank-area.txt')).waitFor();
  assert.equal(await page.locator(row('workspace/blank-area.txt')).count(), 0);
  // A held request checks progress and prevents a session switch from redirecting the batch.
  let release, started;
  const gate = new Promise((resolve) => {
    release = resolve;
  });
  const ready = new Promise((resolve) => {
    started = resolve;
  });
  const uploadsUrl = publicBase + '/v1/sessions/*/workspace/files?*';
  const destinations = [];
  await page.route(uploadsUrl, async (route) => {
    destinations.push(route.request().url());
    if (destinations.length === 1) {
      started();
      await gate;
    }
    await route.continue();
  });
  try {
    await dropFiles(page, folder('attachments'), [
      { name: 'batch-first.txt', content: 'first' },
      { name: 'batch-second.txt', content: 'second' },
    ]);
    await ready;
    await page.locator('#workspace-upload-feedback[data-state=uploading]').waitFor();
    assert.ok(await page.locator('#workspace-upload-progress').isVisible());
    await screenshot(page, 'workspace-upload-progress', prefix);
    await page.locator('#new-session').click();
    await page.waitForFunction((id) => localStorage.getItem('umeko:last-session') !== id, sid);
    await page.locator('#new-session:enabled').waitFor();
    assert.ok(await feedback.isHidden());
    const otherSid = await page.evaluate(() => localStorage.getItem('umeko:last-session'));
    release();
    // Returning to the original chat restores its feedback and uploaded files.
    await page.locator(`.session-tab[data-session-id="${sid}"]`).click();
    await completed();
    await page.locator(row('attachments/batch-second.txt')).waitFor();
    assert.equal(destinations.length, 2);
    assert.ok(destinations.every((url) => url.includes(`/sessions/${sid}/workspace/files?`)));
    const other = await context.request.get(
      publicBase + `/v1/sessions/${otherSid}/workspace/files/raw/attachments/batch-second.txt`,
    );
    assert.equal(other.status(), 404);
  } finally {
    release();
    await page.unroute(uploadsUrl);
  }
}
async function confirm(page, yes = true) {
  await page
    .locator('dialog[open]')
    .getByRole('button', { name: yes ? '确认' : '取消', exact: true })
    .click();
}
async function checkThemes(page, toggle, wanted) {
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
  await page.locator(toggle).click();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light');
  await page.reload();
  assert.equal(await page.locator('html').getAttribute('data-theme'), 'light');
  if (wanted === 'dark') {
    await page.locator(toggle).click();
    await page.reload();
  }
  assert.equal(await page.locator('html').getAttribute('data-theme'), wanted);
  assert.equal(
    await page.evaluate(() => getComputedStyle(document.documentElement).colorScheme),
    wanted,
  );
}
async function pasteFiles(page, files, text = '') {
  return page.locator('#prompt').evaluate(
    (node, { files, text }) => {
      const clipboard = new DataTransfer();
      for (const file of files) {
        clipboard.items.add(
          new File([file.content], file.name, { type: file.type || 'text/plain' }),
        );
      }
      if (text) clipboard.setData('text/plain', text);
      const event = new ClipboardEvent('paste', {
        clipboardData: clipboard,
        bubbles: true,
        cancelable: true,
      });
      node.dispatchEvent(event);
      return event.defaultPrevented;
    },
    { files, text },
  );
}

async function clipboardAttachments(page, context, publicBase, originalSid) {
  await page.locator('#new-session').click();
  await page.locator('#new-session:enabled').waitFor();
  await page.locator('#status-dot.ready').waitFor();
  const sid = await page.evaluate(() => localStorage.getItem('umeko:last-session'));
  assert.notEqual(sid, originalSid);
  const uploadUrl = publicBase + `/v1/sessions/${sid}/files?*`;
  const uploaded = [];
  const onResponse = async (response) => {
    if (
      response.url().startsWith(publicBase + `/v1/sessions/${sid}/files?`) &&
      response.status() === 201
    ) {
      uploaded.push(await response.json());
    }
  };
  page.on('response', onResponse);
  try {
    const prompt = page.locator('#prompt');
    await page.evaluate(() => navigator.clipboard.writeText('第一行\nSecond line'));
    await prompt.fill('left|right');
    await prompt.evaluate((node) => node.setSelectionRange(4, 5));
    await page.keyboard.press('Control+V');
    await page.waitForFunction(
      () => document.querySelector('#prompt').value === 'left第一行\nSecond lineright',
    );
    assert.equal(await page.locator('#attachments .chip-name').count(), 0);

    // Actual browser clipboard + keyboard paste, rather than only dispatching a synthetic image event.
    await page.evaluate(async () => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = 2;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = '#13b8a6';
      ctx.fillRect(0, 0, 2, 2);
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
    });
    await prompt.focus();
    await page.keyboard.press('Control+V');
    await page
      .locator('#attachments .chip-name')
      .filter({ hasText: /\.png$/ })
      .waitFor();
    await page.locator('#send:enabled').waitFor();
    const image = await page.locator('#attachments .chip-name').first().innerText();
    const imageResponse = await context.request.get(
      publicBase + `/v1/sessions/${sid}/workspace/files/raw/attachments/${image}`,
    );
    assert.equal(imageResponse.status(), 200);
    const imageBytes = await imageResponse.body();
    assert.deepEqual(imageBytes.subarray(0, 8), Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]));
    assert.equal(imageBytes.readUInt32BE(16), 2);
    assert.equal(imageBytes.readUInt32BE(20), 2);

    await prompt.fill('left|right');
    await prompt.evaluate((node) => node.setSelectionRange(4, 5));
    assert.equal(
      await pasteFiles(
        page,
        [{ name: 'clipboard.txt', content: 'From clipboard\nSecond line' }],
        ' plus ',
      ),
      true,
    );
    assert.equal(await prompt.inputValue(), 'left plus right');
    await page
      .locator('#attachments .chip-name')
      .getByText('clipboard.txt', { exact: true })
      .waitFor();
    await page.locator('#send:enabled').waitFor();
    assert.equal(
      await (
        await context.request.get(
          publicBase + `/v1/sessions/${sid}/workspace/files/raw/attachments/clipboard.txt`,
        )
      ).text(),
      'From clipboard\nSecond line',
    );

    // One failed file must not discard the valid files, nor leave sending disabled.
    await pasteFiles(page, [
      { name: 'empty.txt', content: '' },
      { name: 'valid.txt', content: 'Still uploaded' },
    ]);
    await page.locator('#attachments .chip-name').getByText('valid.txt', { exact: true }).waitFor();
    await page
      .locator('.attachment-upload-status.error')
      .filter({ hasText: 'empty.txt' })
      .waitFor();
    await page.locator('#send:enabled').waitFor();
    assert.equal(await page.locator('#attachments .chip-name').count(), 3);

    await prompt.fill('CLIPBOARD_ATTACHMENTS');
    const submitted = page.waitForRequest(
      (request) =>
        request.url() === publicBase + `/v1/sessions/${sid}/runs` && request.method() === 'POST',
    );
    await page.locator('#send').click();
    const body = (await submitted).postDataJSON();
    assert.equal(body.input, 'CLIPBOARD_ATTACHMENTS');
    assert.deepEqual(body.attachments.sort(), uploaded.map((file) => file.id).sort());
    assert.equal(body.attachments.length, 3);
    await page.locator('#stop').waitFor({ state: 'hidden' });
    assert.equal(await page.locator('#attachments .chip-name').count(), 0);

    let release, started;
    const gate = new Promise((resolve) => {
      release = resolve;
    });
    const ready = new Promise((resolve) => {
      started = resolve;
    });
    const destinations = [];
    await page.route(uploadUrl, async (route) => {
      destinations.push(route.request().url());
      if (destinations.length === 1) {
        started();
        await gate;
      }
      await route.continue();
    });
    try {
      await prompt.fill('Wait for attachments');
      await pasteFiles(page, [
        { name: 'switch-first.txt', content: 'first' },
        { name: 'switch-second.txt', content: 'second' },
      ]);
      await ready;
      await pasteFiles(page, [{ name: 'switch-first.txt', content: 'another paste' }]);
      assert.equal(destinations.length, 1, 'Repeated pastes queue behind the ongoing upload');
      assert.ok(await page.locator('#send').isDisabled());
      const runsBefore = await (
        await context.request.get(publicBase + `/v1/sessions/${sid}/messages`)
      ).json();
      await prompt.press('Enter');
      const runsAfter = await (
        await context.request.get(publicBase + `/v1/sessions/${sid}/messages`)
      ).json();
      assert.equal(runsAfter.length, runsBefore.length);
      await page.locator(`.session-tab[data-session-id="${originalSid}"]`).click();
      await page.waitForFunction(
        (id) => localStorage.getItem('umeko:last-session') === id,
        originalSid,
      );
      await page.locator('#status-dot.ready').waitFor();
      // Wait for the final queued paste while viewing another session.
      const batchFinished = page.waitForResponse(
        async (response) =>
          response.url().includes('filename=switch-first.txt') &&
          response.status() === 201 &&
          (await response.json()).filename === 'switch-first_1.txt',
      );
      release();
      await batchFinished;
      assert.equal(await page.locator('#attachments .chip-name').count(), 0);
      assert.equal(await page.locator('.attachment-upload-status').count(), 0);
      assert.equal(destinations.length, 3);
      assert.ok(destinations.every((url) => url.includes(`/sessions/${sid}/files?`)));
      assert.equal(
        (
          await context.request.get(
            publicBase +
              `/v1/sessions/${originalSid}/workspace/files/raw/attachments/switch-second.txt`,
          )
        ).status(),
        404,
      );
      await page.locator(`.session-tab[data-session-id="${sid}"]`).click();
      await page
        .locator('#attachments .chip-name')
        .getByText('switch-second.txt', { exact: true })
        .waitFor();
      await page
        .locator('#attachments .chip-name')
        .getByText('switch-first_1.txt', { exact: true })
        .waitFor();
      assert.equal(await page.locator('#attachments .chip-name').count(), 3);
      const raw = publicBase + `/v1/sessions/${sid}/workspace/files/raw/attachments/`;
      assert.equal(await (await context.request.get(raw + 'switch-first.txt')).text(), 'first');
      assert.equal(
        await (await context.request.get(raw + 'switch-first_1.txt')).text(),
        'another paste',
      );
      await page.locator(`.session-tab[data-session-id="${originalSid}"]`).click();
      await page.locator('#status-dot.ready').waitFor();
    } finally {
      release();
      await page.unrouteAll({ behavior: 'wait' });
    }
  } finally {
    page.off('response', onResponse);
  }
}

async function composerButtonsFit(page) {
  const boxes = await page.evaluate(() => {
    const rect = (selector) => {
      const { top, bottom, left, right } = document.querySelector(selector).getBoundingClientRect();
      return { top, bottom, left, right };
    };
    return {
      input: rect('.composer-input'),
      textarea: rect('#prompt'),
      model: rect('#model-picker'),
      send: rect('#send'),
      form: rect('#composer'),
    };
  });
  for (const button of [boxes.model, boxes.send]) {
    assert.ok(
      button.bottom <= boxes.input.bottom && button.bottom <= boxes.form.bottom,
      'Composer buttons stay inside the input and form',
    );
    assert.ok(button.top >= boxes.textarea.bottom, 'Toolbar does not cover typing area');
    assert.ok(
      button.left >= boxes.input.left && button.right <= boxes.input.right,
      'Composer buttons fit horizontally',
    );
  }
  assert.ok(boxes.textarea.bottom - boxes.textarea.top >= 40, 'At least one input line remains');
  assert.ok(boxes.model.right <= boxes.send.left, 'Model picker and send do not overlap');
}
const browser = await chromium.launch({ headless: true });
try {
  for (const prefix of ['', '/doc-master/consistency/image-text']) {
    const adminPrefix = prefix ? '/operations/umeko' : '';
    const directory = await mkdtemp(path.join(tmpdir(), 'umeko-vue-')),
      port = await freePort(),
      adminPort = await freePort(),
      gatewayPort = prefix ? await freePort() : null;
    const base = `http://127.0.0.1:${gatewayPort || port}`,
      publicBase = base + prefix,
      adminBase = (prefix ? base : `http://127.0.0.1:${adminPort}`) + adminPrefix;
    const child = spawn(
      python,
      [
        path.join(root, 'tests/ui_fixture.py'),
        '--port',
        String(port),
        '--admin-port',
        String(adminPort),
        '--directory',
        directory,
        '--prefix',
        prefix,
        '--admin-prefix',
        adminPrefix,
        '--public-url',
        publicBase,
        ...(process.env.UMEKO_UI_FOCUS === 'guide' ? ['--configure-public-url'] : []),
        ...(['obs-preview', 'browser-runtime'].includes(process.env.UMEKO_UI_FOCUS)
          ? ['--filebed-fixture']
          : []),
      ],
      {
        cwd: root,
        env: {
          ...process.env,
          PYTHONPATH: root,
          PYTHONUTF8: '1',
          UMEKO_UI_DIR: path.join(frontendRoot, 'dist'),
        },
        stdio: ['ignore', 'ignore', 'pipe'],
      },
    );
    let diagnostics = '';
    child.stderr.on('data', (chunk) => (diagnostics += chunk.toString()));
    let context, closeProxy;
    try {
      if (prefix)
        closeProxy = await startProxy(directory, gatewayPort, [
          { prefix, port },
          { prefix: adminPrefix, port: adminPort },
        ]);
      await ready(publicBase + '/health', child);
      await ready(adminBase + '/health', child);
      if (prefix) {
        assert.equal((await fetch(base + '/static/ui/missing.js')).status, 404);
        assert.equal((await fetch(base + '/guide/')).status, 404);
        assert.equal((await fetch(base + '/admin/login', { method: 'POST' })).status, 404);
        assert.equal((await fetch(adminBase + '/admin/v1/users')).status, 401);
      }
      const state = JSON.parse(await readFile(path.join(directory, 'state.json'), 'utf8'));
      // Keep host OS language from changing selectors, and exercise both UI locales.
      const locale = prefix ? 'en-US' : 'zh-CN';
      const appearance = prefix ? 'dark' : 'light';
      context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, locale });
      if (process.env.UMEKO_UI_FOCUS === 'guide') {
        const page = await context.newPage();
        for (const entry of [adminBase, publicBase]) {
          await page.goto(entry + '/');
          await page.locator('.guide-link').last().waitFor();
          assert.equal(
            await page.locator('.guide-link').last().getAttribute('href'),
            publicBase + '/guide/',
          );
        }
        const opened = context.waitForEvent('page');
        await page.locator('.guide-link').last().click();
        const handbook = await opened;
        await handbook.waitForLoadState();
        assert.equal(handbook.url(), publicBase + '/guide/');
        await handbook.getByRole('link', { name: '软件架构', exact: true }).first().click();
        await handbook.getByRole('heading', { name: /^软件架构/ }).waitFor();
        assert.ok(
          await handbook
            .locator('article img')
            .evaluateAll(
              (images) =>
                images.length > 0 && images.every((img) => img.complete && img.naturalWidth > 0),
            ),
        );
        await handbook.getByRole('link', { name: '管理员指南', exact: true }).first().click();
        await handbook.getByRole('link', { name: '模型与供应商', exact: true }).first().click();
        await handbook.getByRole('heading', { name: /^模型与供应商/ }).waitFor();
        await handbook
          .locator('article img')
          .evaluateAll((images) => Promise.all(images.map((img) => img.decode())));
        await handbook.getByRole('textbox', { name: '搜索', exact: true }).fill('临时工作台');
        await handbook.locator('.md-search-result__item').first().waitFor();
        assert.ok(
          (await handbook.locator('.md-search-result__list').innerText()).includes('临时工作台'),
        );
        await handbook.keyboard.press('Escape');
        await screenshot(handbook, 'handbook', prefix);
        assert.equal((await fetch(adminBase + '/admin/v1/users')).status, 401);
        console.log(
          `Passed service handbook: ${prefix || '/'} (public URL, user/admin entry, assets, screenshots, navigation, search)`,
        );
        continue;
      }
      if (process.env.UMEKO_UI_FOCUS === 'skills') {
        await context.addInitScript((theme) => {
          localStorage.setItem('umeko:locale', 'zh-CN');
          localStorage.setItem('umeko:theme', theme);
        }, appearance);
        await checkSkillLayout(context, publicBase, adminBase, state, prefix, screenshot);
        console.log(
          `Passed skill layout: ${prefix || '/'} (tree folders, preview, session editing, isolation, reload)`,
        );
        continue;
      }
      if (process.env.UMEKO_UI_FOCUS === 'tools') {
        await context.addInitScript((theme) => {
          localStorage.setItem('umeko:locale', 'zh-CN');
          localStorage.setItem('umeko:theme', theme);
        }, appearance);
        const login = await context.request.post(adminBase + '/admin/login', {
          data: { username: state.username, password: state.password },
        });
        assert.ok(login.ok());
        const users = await (await context.request.get(adminBase + '/admin/v1/users')).json();
        const uid = users.find((user) => user.username === state.username).id;
        const page = await context.newPage();
        await page.goto(adminBase + '/');
        await page.locator('#tab-tools').waitFor();
        await checkToolAccess(page, context, adminBase, state, prefix, screenshot);
        await page.getByRole('button', { name: '退出登录', exact: true }).click();
        await page.locator('.admin-login').waitFor();
        assert.equal((await context.request.get(adminBase + '/admin/v1/tools')).status(), 401);
        assert.equal(
          (
            await context.request.put(adminBase + '/admin/v1/tools/fetch_url', {
              data: { enabled: true },
            })
          ).status(),
          401,
        );
        assert.equal(
          (await context.request.get(adminBase + `/admin/v1/users/${uid}/tool-access`)).status(),
          401,
        );
        assert.equal(
          (
            await context.request.put(adminBase + `/admin/v1/users/${uid}/tool-access`, {
              data: { allowed_tool_names: [] },
            })
          ).status(),
          401,
        );
        console.log(
          `Passed tools management: ${prefix || '/'} (categories, collapse, bilingual search, mobile, grants, save/refresh, prefix isolation and logout)`,
        );
        continue;
      }
      if (process.env.UMEKO_UI_FOCUS === 'temporary') {
        await context.addInitScript(
          ({ language, theme }) => {
            localStorage.setItem('umeko:locale', language);
            localStorage.setItem('umeko:theme', theme);
          },
          { language: prefix ? 'en' : 'zh-CN', theme: appearance },
        );
        await checkTemporaryWorkspace(context, publicBase, state, prefix, screenshot);
        console.log(
          `Passed temporary workspace: ${prefix || '/'} (continuation, scope, skills, expiry, desktop/mobile)`,
        );
        continue;
      }
      const page = await context.newPage(),
        errors = [];
      const adminRequests = [],
        adminAssets = [];
      page.on('request', (r) => {
        if (new URL(r.url()).origin === new URL(adminBase).origin)
          adminRequests.push(new URL(r.url()).pathname);
      });
      page.on('response', (r) => {
        const url = new URL(r.url());
        if (url.origin === new URL(adminBase).origin && url.pathname.includes('/static/'))
          adminAssets.push({ path: url.pathname, status: r.status() });
      });
      page.on('pageerror', (e) => errors.push(e.message));
      await page.goto(adminBase + '/');
      await page.locator('[data-language-select]').selectOption('en');
      await page.getByRole('heading', { name: 'Sign In to Admin Console' }).waitFor();
      await page.reload();
      assert.equal(await page.locator('[data-language-select]').inputValue(), 'en');
      await page.locator('[data-language-select]').selectOption('zh-CN');
      await checkThemes(page, '[data-theme-toggle]', appearance);
      const otherTab = await context.newPage();
      await otherTab.goto(adminBase + '/');
      await otherTab.locator('[data-theme-toggle]').click();
      await page.waitForFunction(
        (value) => document.documentElement.dataset.theme === value,
        appearance === 'light' ? 'dark' : 'light',
      );
      await otherTab.locator('[data-theme-toggle]').click();
      await page.waitForFunction(
        (value) => document.documentElement.dataset.theme === value,
        appearance,
      );
      await otherTab.close();
      await checkAdminAutomation(page, context, adminBase, publicBase, state);
      if (process.env.UMEKO_UI_FOCUS === 'admin-automation')
        await checkAdminAutomationLayout(page, prefix, screenshot, 'admin-automation-login');
      await page.locator('#l-user').fill(state.username);
      await page.locator('#l-pass').fill(state.password);
      await page.getByRole('button', { name: '登录', exact: true }).click();
      await page.locator('#page-access').waitFor();
      assert.ok(
        adminAssets.length >= 3 &&
          adminAssets.every(
            (a) => [200, 304].includes(a.status) && a.path.startsWith(adminPrefix + '/static/ui/'),
          ),
        'Admin scripts, styles and shared modules load with the admin prefix',
      );
      const adminCookie = (await context.cookies()).find((c) => c.name === 'umeko_admin');
      assert.equal(adminCookie.path, adminPrefix || '/');
      if (process.env.UMEKO_UI_FOCUS === 'browser-runtime') {
        await checkBrowserSettings(page, context, adminBase, prefix);
        assert.deepEqual(errors, []);
        console.log(
          `Passed browser settings: ${adminPrefix || '/'} (picker, save, reload, logout)`,
        );
        continue;
      }
      if (process.env.UMEKO_UI_FOCUS === 'obs-preview') {
        await checkFilebedPreview(page, context, adminBase, prefix);
        assert.deepEqual(errors, []);
        console.log(
          `Passed filebed preview: ${adminPrefix || '/'} (folders, text, image, import, logout)`,
        );
        continue;
      }
      if (process.env.UMEKO_UI_FOCUS === 'server-files') {
        const downloadUrl = await checkServerFiles(page, context, adminBase);
        await screenshot(page, 'admin-server-files', prefix);
        await page.getByRole('button', { name: '退出登录' }).click();
        await page.locator('#l-user').waitFor();
        assert.equal((await context.request.get(downloadUrl)).status(), 401);
        assert.deepEqual(errors, []);
        console.log(
          `Passed server files: ${adminPrefix || '/'} (directory, copy, move, download, logout)`,
        );
        continue;
      }
      const accessUrl = adminBase + '/admin/v1/service-access';
      const keepalive = page.locator('#a2a-sse-keepalive');
      await page.getByRole('button', { name: '保存接入方式', exact: true }).waitFor();
      assert.equal(await keepalive.isChecked(), true);
      await keepalive.uncheck();
      const savedAccess = page.waitForResponse(
        (r) => r.url() === accessUrl && r.request().method() === 'PUT',
      );
      await page.getByRole('button', { name: '保存接入方式', exact: true }).click();
      const accessResponse = await savedAccess;
      assert.equal(accessResponse.status(), 200);
      assert.equal((await accessResponse.json()).a2a_sse_keepalive, false);
      const loadedAccess = page.waitForResponse(
        (r) => r.url() === accessUrl && r.request().method() === 'GET',
      );
      await page.reload();
      assert.equal((await (await loadedAccess).json()).a2a_sse_keepalive, false);
      await page.waitForFunction(
        () => document.querySelector('#a2a-sse-keepalive')?.checked === false,
      );
      if (process.env.UMEKO_UI_FOCUS === 'a2a-keepalive') continue;
      if (process.env.UMEKO_UI_FOCUS === 'task-controls') {
        const agentUrl = adminBase + '/admin/v1/agents';
        const { models } = await (await context.request.get(agentUrl)).json();
        const vision = models.find((model) => model.vision).id;
        for (const slug of ['test-reviewer', 'test-reviewer-two']) {
          const created = await context.request.post(agentUrl, {
            data: { slug, name: slug, description: 'Synthetic fixture', group_name: 'Review' },
          });
          assert.equal(created.status(), 201);
        }
        await page.reload();
        await page.locator('#agent-group-filter').selectOption('Review');
        assert.equal(await page.locator('#agent-definitions tr').count(), 2);
        await page.locator('#agent-group-models').click();
        await page.locator('#group-main-model').selectOption(models[0].id);
        await page.locator('#group-vision-model').selectOption(vision);
        const bulkSave = page.waitForResponse(
          (r) => r.url() === adminBase + '/admin/v1/agent-groups/models',
        );
        await page.getByRole('button', { name: '应用到整组', exact: true }).click();
        assert.deepEqual(await (await bulkSave).json(), { updated: 2 });
        await page.getByRole('button', { name: '设置并发', exact: true }).first().click();
        await page.locator('#service-limit-value').fill('2');
        const limitSave = page.waitForResponse(
          (r) =>
            r.url().startsWith(adminBase + '/admin/v1/service-accounts/') &&
            r.request().method() === 'PATCH',
        );
        await page.getByRole('dialog').getByRole('button', { name: '保存', exact: true }).click();
        assert.equal((await (await limitSave).json()).max_concurrent_tasks, 2);
        await page.locator('#tab-resources').click();
        const cleanupUrl = adminBase + '/admin/v1/resources/workspace-cleanup';
        await page.locator('#workspace-tmp-idle').fill('600');
        const cleanupSave = page.waitForResponse(
          (r) => r.url() === cleanupUrl && r.request().method() === 'PATCH',
        );
        await page.getByRole('button', { name: '保存清理设置', exact: true }).click();
        assert.equal((await (await cleanupSave).json()).tmp_idle_seconds, 600);
        await page.getByRole('button', { name: '立即清理', exact: true }).click();
        const manualCleanup = page.waitForResponse(
          (r) => r.url() === cleanupUrl && r.request().method() === 'POST',
        );
        await page.getByRole('dialog').getByRole('button', { name: '确认', exact: true }).click();
        assert.equal((await manualCleanup).status(), 200);
        await page.locator('#workspace-cleanup [role="status"]').waitFor();
        await page.reload();
        await page.locator('#tab-resources').click();
        await page.locator('#workspace-tmp-idle').waitFor();
        assert.equal(await page.locator('#workspace-tmp-idle').inputValue(), '600');
        await page.getByRole('button', { name: '退出登录', exact: true }).click();
        await page.locator('#l-user').waitFor();
        assert.equal((await context.request.get(cleanupUrl)).status(), 401);
        assert.deepEqual(errors, []);
        if (adminPrefix)
          assert.ok(
            adminRequests.every((p) => p.startsWith(adminPrefix + '/') || p === '/favicon.ico'),
          );
        await context.close();
        console.log(
          `Passed task controls: ${prefix || '/'} (group models, credential concurrency, cleanup)`,
        );
        continue;
      }
      await checkAdminAutomation(page, context, adminBase, publicBase, state, { loggedIn: true });
      if (process.env.UMEKO_UI_FOCUS === 'admin-automation') {
        await checkAdminAutomationLayout(page, prefix, screenshot, 'admin-automation-console');
        await page.getByRole('button', { name: '退出登录', exact: true }).click();
        await page.locator('#l-user').waitFor();
        await checkAdminAutomation(page, context, adminBase, publicBase, state);
        assert.equal(
          (
            await context.request.put(adminBase + '/admin/v1/runtime-config', {
              data: { max_tool_iterations: 2 },
            })
          ).status(),
          401,
        );
        assert.deepEqual(errors, []);
        if (adminPrefix)
          assert.ok(
            adminRequests.every((p) => p.startsWith(adminPrefix + '/') || p === '/favicon.ico'),
          );
        await context.close();
        console.log(
          `Passed AI administration: ${prefix || '/'} (copy, bilingual, download, schema, auth, prefixes, desktop/mobile)`,
        );
        continue;
      }
      if (process.env.UMEKO_UI_FOCUS === 'agent-models') {
        await checkAgentModelSettings(page, context, adminBase, state, prefix, screenshot);
        assert.deepEqual(errors, []);
        if (adminPrefix)
          assert.ok(
            adminRequests.every((p) => p.startsWith(adminPrefix + '/') || p === '/favicon.ico'),
          );
        await context.close();
        console.log(
          `Passed agent model settings: ${prefix || '/'} (removed disclosure, model defaults, persistence, bilingual, desktop/mobile)`,
        );
        continue;
      }
      // Account validation, one-off secret, a cancelled deletion and a blocked deletion.
      const builtins = await (await context.request.get(adminBase + '/admin/v1/agents')).json();
      const imageQc = builtins.agents.find((agent) => agent.slug === 'image-qc');
      assert.ok(imageQc, 'First startup includes the image QC agent');
      assert.equal(imageQc.name, '图像质检');
      assert.deepEqual(imageQc.skill_names, ['doc-image-qc.md']);
      const imageQcRow = page.locator('#agent-definitions tr').filter({ hasText: '图像质检' });
      await imageQcRow.waitFor();
      const imageQcCard = await (await context.request.get(imageQc.endpoints.agent_card)).json();
      assert.equal(imageQcCard.skills[0].id, 'doc-image-qc.md');
      assert.ok(imageQcCard.supportedInterfaces[0].url.startsWith(publicBase + '/agent/image-qc/'));
      await page.locator('#sa-create').click();
      assert.match(await page.locator('#sa-feedback').innerText(), /请输入服务账号名称/);
      const accounts = (
        await (await context.request.get(adminBase + '/admin/v1/service-accounts')).json()
      ).accounts;
      await page.locator('#sa-name').fill('UI fixture "<account>"');
      await page.locator('#sa-create').click();
      await page.locator('#service-secret[open]').waitFor();
      await centered(page, '#service-secret');
      const id = await page.locator('#service-client-id').inputValue();
      assert.ok(id);
      assert.ok(await page.locator('#service-token').inputValue());
      assert.equal(await page.locator('.help-popover:popover-open').count(), 0);
      await page.getByRole('button', { name: '凭据保存说明', exact: true }).hover();
      await page.locator('.help-popover:popover-open').waitFor();
      assert.match(await page.locator('.help-popover:popover-open').innerText(), /一次/);
      assert.ok(
        await page.locator('.help-popover:popover-open').evaluate((el) => {
          const b = el.getBoundingClientRect();
          return document.elementFromPoint(b.x + 5, b.y + 5) === el;
        }),
      );
      await page.keyboard.press('Escape');
      assert.ok(await page.locator('#service-secret[open]').isVisible());
      await page.setViewportSize({ width: 390, height: 844 });
      await centered(page, '#service-secret');
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.locator('#service-secret .modal-header button[aria-label=关闭]').click();
      await page.locator('#service-token').waitFor({ state: 'detached' });
      const row = page.locator('#service-accounts tr').filter({ hasText: 'UI fixture' });
      await row.getByRole('button', { name: '删除', exact: true }).click();
      await confirm(page, false);
      assert.ok(await row.isVisible());
      const accountUrl = adminBase + '/admin/v1/service-accounts/' + id;
      await page.route(accountUrl, (r) =>
        r.fulfill({
          status: 409,
          contentType: 'application/json',
          body: JSON.stringify({ detail: '仍有执行任务，请在资源监控中停止' }),
        }),
      );
      await row.getByRole('button', { name: '删除', exact: true }).click();
      await confirm(page);
      await page.getByRole('status').filter({ hasText: '资源监控' }).waitFor();
      assert.ok(await row.isVisible());
      await page.unroute(accountUrl);
      await row.getByRole('button', { name: '删除', exact: true }).click();
      await confirm(page);
      await row.waitFor({ state: 'detached' });
      assert.deepEqual(
        (
          await (await context.request.get(adminBase + '/admin/v1/service-accounts')).json()
        ).accounts.map((a) => a.id),
        accounts.map((a) => a.id),
      );
      // Native Vue model settings persist in the real admin API.
      await checkUserModelAccess(page, context, adminBase, publicBase, state, prefix, screenshot);
      await checkToolAccess(page, context, adminBase, state, prefix, screenshot);
      await page.locator('#tab-providers').click();
      await page.locator('#pd-name').waitFor();
      await page.locator('#ml-' + state.text_model).fill('2');
      await page
        .locator('#ml-' + state.text_model)
        .locator('..')
        .getByRole('button', { name: '保存', exact: true })
        .click();
      await page.getByRole('status').filter({ hasText: '并发上限已设为 2' }).waitFor();
      assert.equal(
        (
          await (await context.request.get(adminBase + '/admin/v1/providers')).json()
        ).providers[0].models.find((m) => m.id === state.text_model).max_concurrent_requests,
        2,
      );
      await page.locator('#pd-name').fill('Renamed Fixture');
      await page.getByRole('button', { name: '保存供应商', exact: true }).click();
      await page.getByRole('status').filter({ hasText: '供应商已保存' }).waitFor();
      assert.equal(
        (await (await context.request.get(adminBase + '/admin/v1/providers')).json()).providers[0]
          .name,
        'Renamed Fixture',
      );
      // Administrator skill creation, dispatch, editing and script test in a fixture library.
      await page.locator('#tab-dskills').click();
      await page.getByRole('button', { name: '新建技能', exact: true }).click();
      await page.locator('#field-name').fill('ui-skill');
      await page.locator('dialog[open]').getByRole('button', { name: '保存', exact: true }).click();
      await page.locator('#sk-content').waitFor();
      const skillSample =
        '---\nname: ui-skill\ndescription: 通用文档检查\n---\n\n' + state.markdown_sample;
      await page.locator('#sk-content').fill(skillSample);
      await page
        .locator('#page-dskills .editor-toolbar')
        .getByRole('button', { name: '保存', exact: true })
        .click();
      await page.getByRole('status').filter({ hasText: '文件已保存' }).last().waitFor();
      await context.grantPermissions(['clipboard-read', 'clipboard-write'], {
        origin: new URL(adminBase).origin,
      });
      await page.locator('#skill-preview').click();
      await page.locator('.skill-document strong').filter({ hasText: '检查已完成' }).waitFor();
      assert.ok(await page.locator('.skill-document .hljs-keyword').count());
      assert.equal(await page.locator('.skill-document table tbody tr').count(), 2);
      await page.locator('.skill-document [data-code-copy]').click();
      await page.locator('.skill-document .code-copy.copied').waitFor();
      assert.equal(
        normalizedText(await page.evaluate(() => navigator.clipboard.readText())),
        'def greet(name):\n    print(f"Hello, {name}!")\n\ngreet("世界")\n',
      );
      assert.equal(await page.locator('.skill-metadata').evaluate((el) => el.open), false);
      await page.locator('.skill-metadata summary').click();
      assert.match(await page.locator('.skill-metadata').innerText(), /通用文档检查/);
      await page.locator('.skill-metadata summary').click();
      await page.locator('#skill-edit').click();
      assert.equal(await page.locator('#sk-content').inputValue(), skillSample);
      assert.equal(
        await page.locator('#sk-content').evaluate((el) => getComputedStyle(el).fontSize),
        '14px',
      );
      await page.getByRole('button', { name: '脚本', exact: true }).click();
      await page.locator('#field-name').fill('ui_script.py');
      await page.locator('dialog[open]').getByRole('button', { name: '保存', exact: true }).click();
      await page.locator('#sk-content').waitFor();
      await page
        .locator('.editor-toolbar')
        .getByRole('button', { name: '保存', exact: true })
        .click();
      await page.waitForFunction(
        () => !document.querySelector('.editor-toolbar').textContent.includes('●'),
      );
      await page.locator('#skill-security').click();
      await page.locator('[data-current-md5]').waitFor();
      await page.locator('[data-approve-skill]').click();
      await page.getByText('当前版本已信任', { exact: true }).waitFor();
      await page.locator('dialog[open]').getByRole('button', { name: '关闭', exact: true }).click();
      await page
        .locator('.editor-toolbar')
        .getByRole('button', { name: '测试', exact: true })
        .click();
      await page.locator('dialog[open]').getByRole('button', { name: '保存', exact: true }).click();
      await page.locator('dialog[open] .json-view').filter({ hasText: '收到参数' }).waitFor();
      await page.locator('dialog[open] .modal-header button[aria-label=关闭]').click();
      await page.getByRole('button', { name: '文件', exact: true }).click();
      await page.locator('#field-name').fill('ui_notes.md');
      await page.locator('dialog[open]').getByRole('button', { name: '保存', exact: true }).click();
      await page.locator('#sk-content').fill('## 成员文档\n\n**执行步骤**：检查图片。\n');
      await page
        .locator('.editor-toolbar')
        .getByRole('button', { name: '保存', exact: true })
        .click();
      await page.locator('.editor-dirty').waitFor({ state: 'hidden' });
      await page.locator('#skill-preview').click();
      await page.locator('.skill-document strong').filter({ hasText: '执行步骤' }).waitFor();
      await page.locator('.skill-file-button').filter({ hasText: 'SKILL.md' }).click();
      await page.locator('.skill-document h1').waitFor();
      assert.equal(await page.locator('#skill-preview').getAttribute('aria-pressed'), 'true');
      await page.waitForFunction(() => document.querySelectorAll('.skill-file-name').length === 3);
      const skillNames = await page.locator('.skill-file-name').evaluateAll((els) =>
        els.map((el) => ({
          x: el.getBoundingClientRect().x,
          font: getComputedStyle(el).fontSize,
        })),
      );
      assert.equal(skillNames.length, 3);
      assert.ok(
        skillNames.every((n) => n.font === '14px') &&
          Math.abs(skillNames[0].x - skillNames[1].x) < 1 &&
          skillNames[2].x < skillNames[0].x,
        'Skill files have readable text and align by directory depth: ' +
          JSON.stringify(skillNames),
      );
      await screenshot(page, 'skills-admin', prefix);
      await page.locator('#skill-edit').click();
      await screenshot(page, 'skills-editor', prefix);
      await page.locator('#skill-preview').click();
      await page.setViewportSize({ width: 390, height: 844 });
      assert.ok(
        await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),
        'Skill library fits mobile',
      );
      await page.setViewportSize({ width: 1440, height: 1000 });
      // Agent fields and generated public Card agree, while private instructions stay private.
      await page.locator('#tab-access').click();
      await page.locator('#agent-new').click();
      await page.locator('#agent-definition-name').fill('UI Agent');
      await page.locator('#agent-definition-slug').fill('ui-agent');
      await page.locator('#agent-definition-description').fill('Generic agent fixture');
      await page.locator('#agent-definition-prompt').fill('PRIVATE_FIXTURE');
      await page.locator('#agent-definition-vision-model').selectOption(state.vision_model);
      await checkAgentModelControls(page, state, prefix, screenshot);
      await page.locator('#agent-definition-skills input').first().check();
      await page.locator('#agent-definition-save').click();
      await page.locator('#agent-definition-feedback').filter({ hasText: '已保存' }).waitFor();
      const agent = (
        await (await context.request.get(adminBase + '/admin/v1/agents')).json()
      ).agents.find((a) => a.slug === 'ui-agent');
      assert.equal(agent.default_vision_model_id, state.vision_model);
      assert.equal(agent.default_model_id, state.text_model);
      assert.equal(await page.locator('#agent-definition-model-disclosure').count(), 0);
      const card = await (await context.request.get(agent.endpoints.agent_card)).json();
      assert.equal(card.name, 'UI Agent');
      assert.ok(!JSON.stringify(card).includes('PRIVATE_FIXTURE'));
      assert.ok(card.skills.length === 1);
      await checkAgentDisclosure(page, context, adminBase, agent, prefix, screenshot);
      assert.equal(
        await page.locator('#agent-definition-slug').evaluate((el) => el.readOnly),
        true,
      );
      await centered(page, '#agent-definition-editor');
      await page.setViewportSize({ width: 390, height: 844 });
      await centered(page, '#agent-definition-editor');
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.locator('#agent-definition-editor .modal-header button[aria-label=关闭]').click();
      await page.mouse.move(1400, 980);
      await screenshot(page, 'admin', prefix);
      await page.locator('#tab-resources').click();
      await page.getByText('模型调用队列', { exact: true }).waitFor();
      await page.locator('#tab-users').click();
      await page.locator('#page-users > header h2').waitFor();
      await page.locator('#tab-sessions').click();
      await page.locator('#page-sessions').waitFor();
      await checkAdminLanguages(page, context, adminBase);
      // Both prefixed apps share an origin, so choose the saved locale for the workspace too.
      await page.locator('[data-language-select]').selectOption(prefix ? 'en' : 'zh-CN');
      await checkRecordInspection(page, context, adminBase, state, prefix, screenshot);
      await checkTemporaryWorkspace(context, publicBase, state, prefix, screenshot);
      // Browser registration, files, module assets, SSE increments, tool folding and cancellation.
      const work = await context.newPage(),
        requests = [],
        assets = [];
      work.on('pageerror', (e) => errors.push(e.message));
      work.on('request', (r) => requests.push(new URL(r.url()).pathname));
      work.on('response', (r) => {
        if (r.url().includes('/static/'))
          assets.push({ path: new URL(r.url()).pathname, status: r.status() });
      });
      await work.addInitScript(() => {
        window.uiDeltas = [];
        const Original = window.EventSource;
        window.EventSource = class extends Original {
          constructor(...args) {
            super(...args);
            this.addEventListener('assistant.delta', (e) =>
              window.uiDeltas.push({ time: performance.now(), text: JSON.parse(e.data).data.text }),
            );
          }
        };
      });
      await work.goto(publicBase + '/');
      await checkThemes(work, '#auth-dialog[open] [data-theme-toggle]', appearance);
      await work.locator('#auth-username').fill('ui-browser');
      await work.locator('#auth-password').fill('fixture-browser-only');
      await work.locator('#register').click();
      await work.locator('#status-dot.ready').waitFor();
      assert.equal(await work.locator('html').getAttribute('lang'), prefix ? 'en' : 'zh-CN');
      assert.equal(await work.locator('#user-name').innerText(), 'ui-browser');
      assert.ok(
        assets.length >= 3 &&
          assets.every(
            (a) => [200, 304].includes(a.status) && a.path.startsWith(prefix + '/static/'),
          ),
        'Static assets: ' + JSON.stringify(assets),
      );
      assert.ok(
        !requests.some((p) => prefix && !p.startsWith(prefix + '/') && p !== '/favicon.ico'),
      );
      await work.locator('#file-actions').click();
      await work.locator('[data-file-action=new-file]').click();
      await work.locator('#file-entry-name').fill('notes.txt');
      await work.locator('#file-entry-form button[type=submit]').click();
      await work.locator('.tree-file').filter({ hasText: 'notes.txt' }).waitFor();
      await work.locator('#file').setInputFiles({
        name: 'table.csv',
        mimeType: 'text/csv',
        buffer: Buffer.from('name,value\nalpha,1\nbeta,2\n'),
      });
      await work.locator('.tree-file').filter({ hasText: 'table.csv' }).click();
      await work.locator('#csv-view').filter({ hasText: 'alpha' }).waitFor();
      assert.ok(
        (await work.locator('#download-file').getAttribute('href')).startsWith(prefix + '/v1/'),
      );
      const [download] = await Promise.all([
        work.waitForEvent('download'),
        work.locator('#download-file').click(),
      ]);
      assert.equal(download.suggestedFilename(), 'table.csv');
      assert.equal(await download.failure(), null);
      // Long labels, mixed file types and shrinking the composer reproduce the reported layout bugs.
      const session = (await (await context.request.get(publicBase + '/v1/sessions')).json())[0];
      const longTitle = '超长会话标题与文件布局回归验证 '.repeat(4);
      assert.ok(
        (
          await context.request.patch(publicBase + `/v1/sessions/${session.id}/title`, {
            data: { title: longTitle },
          })
        ).ok(),
      );
      const entries = [
        'generate/01-notes.md',
        'generate/02-image.png',
        'generate/03-result.json',
        'generate/04-report.html',
        'generate/05-bundle.zip',
        'generate/reports',
        'generate/reports/nested.txt',
      ];
      for (const entry of entries) {
        assert.ok(
          (
            await context.request.post(
              publicBase + `/v1/sessions/${session.id}/workspace/entries`,
              { data: { path: entry, type: entry === 'generate/reports' ? 'directory' : 'file' } },
            )
          ).ok(),
        );
      }
      await work.reload();
      await work.locator('#status-dot.ready').waitFor();
      const tab = work.locator('.session-tab.active');
      assert.equal(await tab.getAttribute('title'), longTitle.trim());
      const titleSize = await tab
        .locator('.session-label')
        .evaluate((el) => ({ width: el.clientWidth, full: el.scrollWidth }));
      assert.ok(
        titleSize.full > titleSize.width && titleSize.width > 0,
        'Long session title is constrained for ellipsis',
      );
      const generate = work
        .locator('.tree-dir')
        .filter({ has: work.locator('summary[data-path="generate"]') })
        .first();
      const fileLabels = await generate
        .locator(':scope > .tree-children > .tree-file-row .file-name')
        .evaluateAll((els) => els.map((el) => el.getBoundingClientRect().x));
      assert.equal(fileLabels.length, 5);
      assert.ok(
        fileLabels.every((x) => Math.abs(x - fileLabels[0]) < 1),
        'Sibling names align across file types',
      );
      const folderLabel = await work
        .locator('summary[data-path="generate/reports"] .file-name')
        .boundingBox();
      assert.ok(
        Math.abs(folderLabel.x - fileLabels[0]) < 1,
        'Sibling folder and file labels align',
      );
      await work.locator('summary[data-path="generate/reports"]').click();
      const nested = await work
        .locator('.tree-file[data-path="generate/reports/nested.txt"] .file-name')
        .boundingBox();
      assert.ok(nested.x - fileLabels[0] >= 20, 'Nested files have a clear extra indent');
      assert.equal(await generate.locator('.tree-file .tree-icon').count(), 6);
      const iconSizes = await generate
        .locator('.tree-icon')
        .evaluateAll((els) => els.map((el) => el.getBoundingClientRect().width));
      assert.ok(
        iconSizes.every((width) => width === 20),
        'All file and folder icons have the same size',
      );
      await work.locator('#composer-resizer').focus();
      for (let i = 0; i < 15; i++) await work.keyboard.press('ArrowDown');
      await composerButtonsFit(work);
      await work.locator('#file').setInputFiles(
        ['first.txt', 'second.txt', 'third.txt'].map((name) => ({
          name,
          mimeType: 'text/plain',
          buffer: Buffer.from('layout fixture'),
        })),
      );
      await work.locator('#attachments .chip').nth(2).waitFor();
      await composerButtonsFit(work);
      await work.locator('#user-menu summary').click();
      await work.locator('#user-settings').click();
      await work.locator('#user-settings-dialog[open]').waitFor();
      await centered(work, '#user-settings-dialog');
      assert.equal(await work.locator('#user-settings-dialog .eyebrow').count(), 0);
      assert.equal(await work.locator('.help-popover:popover-open').count(), 0);
      await work.locator('#user-settings-dialog legend .help-trigger').hover();
      await work
        .locator('.help-popover:popover-open')
        .filter({ hasText: prefix ? 'default' : '跟随默认' })
        .waitFor();
      await work.keyboard.press('Escape');
      assert.ok(
        await work.locator('#user-settings-dialog').isVisible(),
        'Escape closes help before its dialog',
      );
      await screenshot(work, 'settings', prefix);
      await work.locator('#user-settings-cancel').click();
      await work.locator('.tree-file[data-path="attachments/table.csv"]').click();
      await work.locator('#csv-view').filter({ hasText: 'alpha' }).waitFor();
      await screenshot(work, 'layout', prefix);
      await work.locator('#composer-resizer').dblclick();
      await work.locator('#toggle-preview').click();
      await work.locator('#prompt').fill('Stream fixture');
      await work.locator('#send').click();
      await work.locator('#tool-activity:not(.hidden)').waitFor();
      await work.locator('#messages').filter({ hasText: 'STREAM_UI_OK' }).waitFor();
      await work.locator('#stop').waitFor({ state: 'hidden' });
      const deltas = await work.evaluate(() => window.uiDeltas);
      assert.equal(deltas.length, 3);
      assert.ok(
        deltas[2].time - deltas[0].time >= 500,
        `Live SSE deltas: ${JSON.stringify(deltas)}`,
      );
      assert.ok(requests.some((p) => p.startsWith(prefix + '/v1/runs/') && p.endsWith('/events')));
      assert.equal(await work.locator('.tool-history').count(), 1);
      assert.equal(await work.locator('.tool-history').evaluate((el) => el.open), false);
      await work.locator('.tool-history summary').click();
      assert.equal(await work.locator('.tool-history-list .agent-action').count(), 20);
      await work.locator('.tool-history-list .agent-action').first().click();
      await work.locator('#tool-detail-dialog[open]').waitFor();
      const directoryRequest = JSON.stringify({ directory: 'workspace' }, null, 2);
      assert.equal(await work.locator('#tool-detail-request').textContent(), directoryRequest);
      assert.equal(await work.locator('#tool-detail-result').textContent(), state.directory_sample);
      assert.equal(
        await work.locator('#tool-detail-title').innerText(),
        prefix ? 'List Directory' : '查看目录树',
      );
      assert.ok(await work.locator('#tool-detail-meta .tool-detail-status.completed').isVisible());
      const toolStyles = await work.locator('#tool-detail-dialog').evaluate((el) => {
        const style = (selector) => getComputedStyle(el.querySelector(selector));
        return {
          metadata: style('#tool-detail-meta').fontSize,
          name: style('#tool-detail-meta code').fontSize,
          request: style('#tool-detail-request').fontSize,
          result: style('#tool-detail-result').fontSize,
          whitespace: style('#tool-detail-result').whiteSpace,
        };
      });
      assert.ok(
        [toolStyles.metadata, toolStyles.name, toolStyles.request, toolStyles.result].every(
          (size) => parseFloat(size) >= 14,
        ),
      );
      assert.equal(toolStyles.whitespace, 'pre-wrap');
      await centered(work, '#tool-detail-dialog');
      await screenshot(work, 'tool-directory', prefix);
      await work.locator('#tool-detail-close').click();
      await work.locator('.tool-history-list .agent-action').nth(1).click();
      assert.equal(
        await work.locator('#tool-detail-title').innerText(),
        prefix ? 'Read Skill File' : '读取技能文件',
      );
      assert.equal(await work.locator('#tool-detail-result').textContent(), state.markdown_sample);
      assert.equal(
        await work.locator('#tool-detail-result').locator('h1, strong, script').count(),
        0,
        'Tool results stay plain text',
      );
      await screenshot(work, 'tool-skill', prefix);
      await work.locator('#tool-detail-close').click();
      await work.locator('.tool-history summary').click();
      await work.locator('.tree-file').filter({ hasText: 'table.csv' }).click();
      await work.locator('#csv-view').filter({ hasText: 'alpha' }).waitFor();
      await screenshot(work, 'workspace', prefix);
      await work.locator('#toggle-preview').click();
      await work.reload();
      await work.locator('#status-dot.ready').waitFor();
      assert.ok((await work.locator('#messages').innerText()).includes('STREAM_UI_OK'));
      assert.equal(await work.locator('.tool-history-list .agent-action').count(), 20);
      await work.locator('.tool-history summary').first().click();
      await work.locator('.tool-history-list .agent-action').first().click();
      assert.equal(await work.locator('#tool-detail-request').textContent(), directoryRequest);
      assert.equal(
        await work.locator('#tool-detail-result').textContent(),
        state.directory_sample,
        'Restored JSON-encoded tree has the same lines as live output',
      );
      await work.locator('#tool-detail-close').click();
      await work.locator('.tool-history summary').first().click();
      // Markdown files and streamed replies share the renderer and copy controls.
      await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: base });
      await work.locator('#file').setInputFiles({
        name: 'report.md',
        mimeType: 'text/markdown',
        buffer: Buffer.from(state.markdown_sample),
      });
      await work.locator('.tree-file[data-path="attachments/report.md"]').click();
      await work.locator('#markdown-view strong').filter({ hasText: '检查已完成' }).waitFor();
      assert.equal(await work.locator('#markdown-view table tbody tr').count(), 2);
      assert.ok(await work.locator('#markdown-view .hljs-keyword').count());
      assert.equal(await work.locator('#markdown-rendered').getAttribute('aria-pressed'), 'true');
      const toggle = work.locator('#toggle-preview');
      const openBox = await toggle.boundingBox();
      await toggle.click();
      assert.ok(await work.locator('#preview-panel').isHidden());
      assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
      const closedBox = await toggle.boundingBox();
      assert.ok(
        Math.abs(openBox.y - closedBox.y) < 1 &&
          Math.abs(openBox.x + openBox.width - closedBox.x - closedBox.width) < 1,
        'Preview toggle stays in the same header position',
      );
      await toggle.click();
      assert.ok(
        await work.locator('#markdown-view').isVisible(),
        'Reopening preserves the selected file',
      );
      assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
      await work.locator('#markdown-source').click();
      assert.ok(
        await work.locator('#copy-file-code').isHidden(),
        'Source mode has one copy control',
      );
      assert.equal(
        normalizedText(await work.locator('#code-view').innerText()),
        state.markdown_sample,
      );
      assert.ok(await work.locator('#markdown-view').isHidden());
      await work.locator('#copy-markdown').click();
      await work.locator('#copy-markdown.copied').waitFor();
      assert.equal(
        normalizedText(await work.evaluate(() => navigator.clipboard.readText())),
        state.markdown_sample,
      );
      await screenshot(work, 'markdown-source', prefix);
      await work.locator('#markdown-rendered').click();
      const expectedCode = 'def greet(name):\n    print(f"Hello, {name}!")\n\ngreet("世界")\n';
      await work.locator('#markdown-view [data-code-copy]').click();
      await work.locator('#markdown-view .code-copy.copied').waitFor();
      assert.equal(
        normalizedText(await work.evaluate(() => navigator.clipboard.readText())),
        expectedCode,
      );
      await work.locator('#markdown-view .message-file-link').click();
      await work.locator('#csv-view').filter({ hasText: 'alpha' }).waitFor();
      assert.ok(
        await work.locator('#markdown-toolbar').isHidden(),
        'Markdown controls disappear for other file types',
      );
      const expectedFileCode = 'def greet(name):\n    print(f"Hello, {name}!")\n\ngreet("世界")\n';
      await work.locator('#file').setInputFiles({
        name: 'example.py',
        mimeType: 'text/plain',
        buffer: Buffer.from(expectedFileCode),
      });
      await work.locator('.tree-file[data-path="attachments/example.py"]').click();
      await work.locator('#code-panel .hljs-keyword').first().waitFor();
      await work.locator('#copy-file-code').click();
      await work.locator('#copy-file-code.copied').waitFor();
      assert.equal(
        normalizedText(await work.evaluate(() => navigator.clipboard.readText())),
        expectedFileCode,
      );
      await work.locator('#prompt').fill('MARKDOWN_TEST');
      await work.locator('#send').click();
      await work.locator('#messages strong').filter({ hasText: '检查已完成' }).waitFor();
      assert.ok(
        await work.locator('#stop').isVisible(),
        'Partial streamed Markdown renders before completion',
      );
      await work.locator('#stop').waitFor({ state: 'hidden' });
      const answer = work.locator('.message.assistant').last();
      assert.ok(await answer.locator('.hljs-keyword').count());
      assert.equal(await answer.locator('table tbody tr').count(), 2);
      await answer.locator('[data-code-copy]').click();
      await answer.locator('.code-copy.copied').waitFor();
      assert.equal(
        normalizedText(await work.evaluate(() => navigator.clipboard.readText())),
        expectedCode,
      );
      await work.locator('.tree-file[data-path="attachments/report.md"]').click();
      await work.locator('#markdown-view table').waitFor();
      await screenshot(work, 'markdown', prefix);
      await work.reload();
      await work.locator('#status-dot.ready').waitFor();
      assert.equal(
        await toggle.getAttribute('aria-expanded'),
        'true',
        'Preview open state survives refresh',
      );
      assert.ok(
        await work.locator('#messages .hljs-keyword').count(),
        'Persisted replies render with the same highlighting',
      );
      await toggle.click();
      await work.locator('.sidebar-tab[data-section="skills"]').click();
      const clientSkillName = 'browser-skill-with-a-long-name-for-document-image-checking.md';
      assert.equal(await work.locator('#skills-panel .resource-toolbar').count(), 0);
      assert.ok(
        (
          await context.request.post(
            publicBase + `/v1/sessions/${session.id}/client/skills?filename=${clientSkillName}`,
            { data: skillSample, headers: { 'Content-Type': 'text/markdown; charset=utf-8' } },
          )
        ).ok(),
      );
      await work.locator('#refresh-tree').click();
      const clientSkill = work
        .locator('.resource-open')
        .filter({ hasText: clientSkillName.replace(/\.md$/, '') });
      await clientSkill.click();
      const skillSwitch = work
        .locator('.resource-item')
        .filter({ has: clientSkill })
        .locator('.resource-mount');
      assert.equal(
        await skillSwitch.getAttribute('title'),
        prefix ? 'Enable on demand' : '启用按需使用',
      );
      await skillSwitch.click();
      await work.locator('.resource-mount.attached').waitFor();
      assert.equal(
        (
          await (
            await context.request.get(
              publicBase + `/v1/sessions/${session.id}/client/skills/${clientSkillName}`,
            )
          ).json()
        ).mounted,
        true,
      );
      await work.reload();
      await work.locator('#status-dot.ready').waitFor();
      await work.locator('.sidebar-tab[data-section="skills"]').click();
      await clientSkill.click();
      assert.equal(
        await skillSwitch.getAttribute('title'),
        prefix ? 'Disable on demand' : '停用按需使用',
      );
      await skillSwitch.click();
      await work.locator('.resource-mount.attached').waitFor({ state: 'hidden' });
      await work.locator('#markdown-view strong').filter({ hasText: '检查已完成' }).waitFor();
      assert.equal(
        await work.locator('#markdown-view .skill-metadata').evaluate((el) => el.open),
        false,
      );
      assert.ok(await work.locator('#resource-editor').isHidden());
      assert.equal(await clientSkill.locator('.tree-icon').count(), 1);
      assert.equal(await clientSkill.evaluate((el) => getComputedStyle(el).fontSize), '14px');
      assert.ok(
        await clientSkill
          .locator('.resource-name')
          .evaluate((el) => el.scrollWidth > el.clientWidth),
        'Long skill names have ellipsis',
      );
      await screenshot(work, 'skills-workspace', prefix);
      await work.locator('#markdown-source').click();
      assert.equal(await work.locator('#resource-editor').inputValue(), skillSample);
      assert.equal(
        await work.locator('#resource-editor').evaluate((el) => getComputedStyle(el).fontSize),
        '14px',
      );
      const editedSkill = skillSample + '\n**已补充步骤**：核对文件名。\n';
      await work.locator('#resource-editor').fill(editedSkill);
      await work.locator('#markdown-rendered').click();
      await work.locator('#markdown-view strong').filter({ hasText: '已补充步骤' }).waitFor();
      await work.locator('#save-resource').click();
      await work.waitForFunction(() => !document.querySelector('#save-resource').disabled);
      await clientSkill.click();
      await work.locator('#markdown-view strong').filter({ hasText: '已补充步骤' }).waitFor();
      await work.locator('#toggle-preview').click();
      await work.locator('#toggle-preview').click();
      assert.ok(await work.locator('#markdown-view').isVisible());
      await work.locator('#toggle-preview').click();
      await work.locator('.sidebar-tab[data-section="workspace"]').click();
      // Hold the creation response to reproduce a fast click before the Run ID arrives.
      let releaseCreation;
      const creationGate = new Promise((resolve) => {
        releaseCreation = resolve;
      });
      const runsUrl = publicBase + '/v1/sessions/*/runs';
      await work.route(runsUrl, async (route) => {
        const response = await route.fetch();
        await creationGate;
        await route.fulfill({ response });
      });
      try {
        await work.locator('#prompt').fill('STOP_TEST');
        await work.locator('#send').click();
        await work.locator('#stop:not(.hidden)').waitFor();
        assert.ok(await work.locator('#stop').isDisabled());
        releaseCreation();
        // Playwright waits for the button to become enabled after task creation.
        await work.locator('#stop').click();
        await work.locator('#stop').waitFor({ state: 'hidden' });
      } finally {
        releaseCreation();
        await work.unroute(runsUrl);
      }
      assert.match(await work.locator('#messages').innerText(), /任务已停止/);
      assert.ok(requests.some((p) => p.startsWith(prefix + '/v1/runs/') && p.endsWith('/cancel')));
      await workspaceDrops(work, context, publicBase, session.id, prefix);
      await treeSelectionWorkflow(work, context, publicBase, session.id, prefix);
      await clipboardAttachments(work, context, publicBase, session.id);
      await work.setViewportSize({ width: 390, height: 844 });
      await work.locator('.workbench-title [data-theme-toggle]').click();
      assert.equal(
        await work.locator('html').getAttribute('data-theme'),
        appearance === 'light' ? 'dark' : 'light',
      );
      await work.locator('.workbench-title [data-theme-toggle]').click();
      assert.ok(await work.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
      assert.ok(await work.locator('#prompt').isVisible());
      await composerButtonsFit(work);
      await work.locator('.tree-file[data-path="attachments/report.md"]').click();
      await work.locator('#markdown-view table').waitFor();
      assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
      assert.ok(await work.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
      await toggle.click();
      assert.ok(await work.locator('#preview-panel').isHidden());
      await work.locator('.tool-history summary').first().click();
      await work.locator('.tool-history-list .agent-action').first().click();
      await centered(work, '#tool-detail-dialog');
      assert.equal(await work.locator('#tool-detail-result').textContent(), state.directory_sample);
      assert.ok(await work.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1));
      await screenshot(work, 'tool-directory-mobile', prefix);
      await work.locator('#tool-detail-close').click();
      await page.locator('.sidebar-footer .icon-button').click();
      await page.locator('#l-user').waitFor();
      assert.equal((await context.request.get(adminBase + '/admin/v1/me')).status(), 401);
      for (const route of ['/admin/v1/tools', '/admin/v1/users/not-logged-in/tool-access'])
        assert.equal((await context.request.get(adminBase + route)).status(), 401);
      assert.equal(
        (
          await context.request.put(adminBase + '/admin/v1/tools/fetch_url', {
            data: { enabled: false },
          })
        ).status(),
        401,
      );
      assert.equal(
        (
          await context.request.put(adminBase + '/admin/v1/users/not-logged-in/tool-access', {
            data: { allowed_tool_names: [] },
          })
        ).status(),
        401,
      );
      assert.ok(!(await context.cookies()).some((c) => c.name === 'umeko_admin'));
      assert.ok(
        adminRequests.every((p) => p.startsWith(adminPrefix + '/')),
        'Every admin page, resource, login, logout and management request includes the admin prefix',
      );
      assert.deepEqual(errors, []);
      const skillContext = await browser.newContext({
        viewport: { width: 1440, height: 1000 },
        locale: 'zh-CN',
      });
      try {
        await skillContext.addInitScript((theme) => {
          localStorage.setItem('umeko:locale', 'zh-CN');
          localStorage.setItem('umeko:theme', theme);
        }, appearance);
        await checkSkillLayout(skillContext, publicBase, adminBase, state, prefix, screenshot);
      } finally {
        await skillContext.close();
      }
      console.log(
        `Passed browser workflows: ${prefix || '/'} (${locale}, ${appearance}, Markdown preview/source, live rendering, highlighted code and clipboard, consistent preview toggle, skill tree/Markdown/edit/save/member files, long titles, file tree multi-selection/keyboard/context menu/batch copy-cut-paste-delete/drag/partial failure/session isolation, composer, admin, files, external file drops/root/nested/blank/duplicates/partial failure/progress/session switching/internal move, 20 folded tools, cancellation, desktop/mobile)`,
      );
    } catch (e) {
      if (diagnostics) console.error(diagnostics);
      throw e;
    } finally {
      await context?.close();
      await closeProxy?.();
      if (child.exitCode === null) {
        child.kill();
        await Promise.race([new Promise((resolve) => child.once('exit', resolve)), wait(5000)]);
      }
      await rm(directory, { recursive: true, force: true, maxRetries: 3 });
    }
  }
} finally {
  await browser.close();
}
