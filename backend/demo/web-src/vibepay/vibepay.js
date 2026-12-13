/**
 * Vibe Pay 接入（AI 积分包）
 * ------------------------------------------------------------
 * 统一使用 @weavefox/app-sdk 的 createWeaveFoxClient，通过 app_services
 * 返回的 runtimeEndpoint 调用 vibe-pay 服务，不保存任何 token / 密钥。
 *
 * publicId / endpoint 由 Builder 应用身份与运行服务返回：
 *   publicId : ztzyqghviqchlgesx
 *   endpoint : https://www.weavefox.cn
 * 可在 window.__APP_CONFIG__ 中覆盖 VIBEPAY_PUBLIC_ID / VIBEPAY_ENDPOINT。
 */
import { createWeaveFoxClient } from './lib/app-sdk.js';

const CFG = window.__APP_CONFIG__ || {};
const PUBLIC_ID = CFG.VIBEPAY_PUBLIC_ID || 'ztzyqghviqchlgesx';
const ENDPOINT = CFG.VIBEPAY_ENDPOINT || 'https://www.weavefox.cn';
const BUYER_KEY = 'ai-study-vibepay-buyer-v1';
const PENDING_KEY = 'ai-study-vibepay-pending-v1';
const RECORDS_IMG = 'https://mdn.alipayobjects.com/huamei_4qpv3u/afts/img/a-cVSqxWPZgAAAAAQFAAAAgAeocTAQFr/original';

let client = null;
let clientError = null;
let lastProducts = [];
let currentProduct = null;
let busy = false;

function makeId(prefix) {
  const rand = (globalThis.crypto && crypto.randomUUID)
    ? crypto.randomUUID()
    : (Date.now().toString(36) + '-' + Math.random().toString(36).slice(2));
  return prefix + '-' + rand;
}

/** 买家 ID 必须稳定：同一浏览器同一用户始终一致，不写死、不让用户填写。 */
function getBuyerId() {
  let id = null;
  try { id = localStorage.getItem(BUYER_KEY); } catch (e) { /* ignore */ }
  if (!id) {
    id = makeId('buyer');
    try { localStorage.setItem(BUYER_KEY, id); } catch (e) { /* ignore */ }
  }
  return id;
}

function readPending() {
  try { return JSON.parse(localStorage.getItem(PENDING_KEY) || 'null'); } catch (e) { return null; }
}
function writePending(value) {
  try { localStorage.setItem(PENDING_KEY, value ? JSON.stringify(value) : ''); } catch (e) { /* ignore */ }
}

function getClient() {
  if (client) return client;
  if (clientError) throw clientError;
  if (!PUBLIC_ID || PUBLIC_ID === '<pending>') {
    clientError = new Error('应用身份缺失，暂不能购买');
    throw clientError;
  }
  try {
    client = createWeaveFoxClient({ publicId: PUBLIC_ID, endpoint: ENDPOINT });
  } catch (e) {
    clientError = e;
    throw e;
  }
  return client;
}

function pickList(payload) {
  if (!payload) return [];
  if (Array.isArray(payload)) return payload;
  const data = payload.data !== undefined ? payload.data : payload;
  if (Array.isArray(data)) return data;
  if (data && Array.isArray(data.products)) return data.products;
  if (data && Array.isArray(data.list)) return data.list;
  if (data && Array.isArray(data.records)) return data.records;
  return [];
}

function productName(p) {
  return p.productName || p.name || p.title || 'AI 积分包';
}
function productId(p) {
  return p.outProductId || p.productId || p.id || '';
}
function productEnabled(p) {
  const s = String(p.status || p.capabilityStatus || p.state || '').toUpperCase();
  return !s || s === 'ENABLED' || s === 'ONLINE';
}

/** 从查询结果里尽力取积分余额（服务字段以实际返回为准，取不到就显示“—”）。 */
function pickPoints(payload) {
  const data = payload && payload.data !== undefined ? payload.data : payload;
  if (!data || typeof data !== 'object') return null;
  const keys = ['points', 'point', 'quota', 'balance', 'remainPoints', 'remaining', 'amount'];
  for (let i = 0; i < keys.length; i++) {
    const v = data[keys[i]];
    if (typeof v === 'number') return v;
  }
  if (data.quota && typeof data.quota.remaining === 'number') return data.quota.remaining;
  return null;
}

function esc(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

function ensureStyles() {
  if (document.getElementById('vp-styles')) return;
  const style = document.createElement('style');
  style.id = 'vp-styles';
  style.textContent = `
  #vpMask{position:fixed;inset:0;z-index:120;background:rgba(43,33,24,.42);display:flex;align-items:flex-end;justify-content:center;opacity:0;pointer-events:none;transition:opacity .18s}
  #vpMask.on{opacity:1;pointer-events:auto}
  #vpPanel{width:100%;max-width:520px;max-height:86vh;overflow:auto;background:var(--card,#FCF8EF);color:var(--ink,#2B2118);border-radius:16px 16px 0 0;padding:18px 18px 22px;box-shadow:0 -12px 40px rgba(43,33,24,.18)}
  @media(min-width:640px){#vpMask{align-items:center}#vpPanel{border-radius:16px;max-height:82vh}}
  .vp-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px}
  .vp-head b{font-size:17px}
  .vp-close{border:0;background:transparent;font-size:22px;line-height:1;color:var(--ink-3,#6E5F46);cursor:pointer;padding:2px 6px}
  .vp-card{border:1px solid var(--line,#DDD2BC);background:var(--card,#FCF8EF);border-radius:12px;padding:14px;margin-top:10px}
  .vp-row{display:flex;align-items:center;justify-content:space-between;gap:10px}
  .vp-muted{color:var(--ink-3,#6E5F46);font-size:12.5px;line-height:1.65;margin-top:6px}
  .vp-primary{width:100%;margin-top:12px;border:1px solid var(--accent,#A24B2B);background:var(--accent,#A24B2B);color:#fff;border-radius:10px;padding:11px 14px;font-size:15px;cursor:pointer}
  .vp-primary[disabled]{opacity:.55;cursor:not-allowed}
  .vp-ghost{border:1px solid var(--line,#DDD2BC);background:transparent;color:var(--ink,#2B2118);border-radius:10px;padding:9px 12px;font-size:13px;cursor:pointer}
  .vp-qr{display:block;margin:12px auto 4px;width:200px;height:200px;border:1px solid var(--line,#DDD2BC);border-radius:12px;background:#fff;object-fit:contain}
  .vp-tag{display:inline-block;font-size:12px;padding:2px 8px;border-radius:999px;background:var(--accent-bg,#F3E3D3);color:var(--accent,#A24B2B)}
  .vp-err{color:var(--danger,#B33A2B);font-size:13px;line-height:1.6}
  .vp-link{display:inline-block;padding:10px 14px;border-radius:10px;background:var(--accent,#A24B2B);color:#fff;text-decoration:none;font-size:14px;margin-top:10px}
  `;
  document.head.appendChild(style);
}

function ensureDom() {
  ensureStyles();
  if (document.getElementById('vpMask')) return;
  const wrap = document.createElement('div');
  wrap.id = 'vpMask';
  wrap.innerHTML = '<div id="vpPanel" role="dialog" aria-modal="true" aria-label="AI 积分包"><div class="vp-head"><b>AI 积分包</b><button class="vp-close" type="button" aria-label="关闭">×</button></div><div id="vpBody"></div></div>';
  document.body.appendChild(wrap);
  wrap.addEventListener('click', (e) => { if (e.target === wrap) close(); });
  wrap.querySelector('.vp-close').addEventListener('click', close);
}

function body() { return document.getElementById('vpBody'); }

function render(html) {
  ensureDom();
  body().innerHTML = html;
  document.getElementById('vpMask').classList.add('on');
}

function close() {
  const m = document.getElementById('vpMask');
  if (m) m.classList.remove('on');
}

function showLoading(text) {
  render('<div class="vp-card"><div class="vp-row"><b>正在加载</b><span class="vp-tag">请稍候</span></div><div class="vp-muted">' + esc(text || '正在连接 Vibe Pay…') + '</div></div>');
}

function showError(message, retry) {
  const btn = retry ? '<button class="vp-ghost" style="margin-top:12px" type="button" data-vp-retry>重试</button>' : '';
  render('<div class="vp-card"><div class="vp-err">' + esc(message) + '</div>' + btn + '</div>');
  const r = body().querySelector('[data-vp-retry]');
  if (r && retry) r.addEventListener('click', retry);
}

function renderProducts(products, points) {
  const list = products.filter(productEnabled);
  const items = list.map((p) => {
    const pid = productId(p);
    const desc = p.description || p.desc || '积分用于抵扣文档解析与 AI 追问分析';
    const plans = Array.isArray(p.chargingOptions) ? p.chargingOptions : [];
    const planHtml = plans.map((o) => {
      const label = o.displayName || '积分包';
      const amount = o.quotaAmount ? (o.quotaAmount + ' 积分') : '';
      const price = o.price ? ('¥' + o.price) : '';
      return '<div class="vp-row" style="padding:10px 0;border-top:1px dashed var(--line,#DDD2BC)">' +
        '<div><b>' + esc(label) + '</b><div class="vp-muted" style="margin-top:2px">' + esc(amount) + '</div></div>' +
        '<div style="text-align:right"><b>' + esc(price) + '</b><div style="margin-top:4px">' +
        '<button class="vp-ghost" type="button" data-vp-buy="' + esc(pid) + '" data-vp-sku="' + esc(o.skuId || '') + '"' +
        (pid ? '' : ' disabled') + '>购买</button></div></div></div>';
    }).join('');
    return '<div class="vp-card"><div class="vp-row"><b>' + esc(productName(p)) + '</b>' +
      '<span class="vp-tag">已上架</span></div><div class="vp-muted">' + esc(desc) + '</div>' +
      (planHtml || '<button class="vp-primary" type="button" data-vp-buy="' + esc(pid) + '" data-vp-sku=""' + (pid ? '' : ' disabled') + '>立即购买</button>') +
      '</div>';
  }).join('');

  const listHtml = items || '<div class="vp-card"><div class="vp-muted">当前暂无可购买的商品。若刚完成价格配置，请稍后重试。</div></div>';

  render(
    '<div class="vp-card"><div class="vp-row"><b>我的积分</b><span class="vp-tag" id="vpPoints">' +
    (points === null || points === undefined ? '—' : esc(points)) + '</span></div>' +
    '<div class="vp-muted">积分到账后可用于文档解析与 AI 追问分析；购买前请确认商品状态为已启用。</div>' +
    '<button class="vp-ghost" style="margin-top:10px" type="button" data-vp-refresh data-vp-label="刷新余额">刷新余额</button></div>' +
    listHtml +
    '<div class="vp-card"><div class="vp-row"><b>查看购买记录</b></div>' +
    '<div class="vp-muted">打开支付宝扫一扫，可查看已购记录与电子凭证。</div>' +
    '<img class="vp-qr" alt="支付宝购买记录二维码" src="' + RECORDS_IMG + '"></div>'
  );

  body().querySelectorAll('[data-vp-buy]').forEach((el) => {
    el.addEventListener('click', () => buy(el.getAttribute('data-vp-buy'), el.getAttribute('data-vp-sku') || '', el));
  });
  const refresh = body().querySelector('[data-vp-refresh]');
  if (refresh) refresh.addEventListener('click', () => refreshPoints(refresh));
}

async function load() {
  showLoading();
  try {
    const c = getClient();
    const products = pickList(await c.vibePay.listProducts());
    lastProducts = products;
    const p = products.filter(productEnabled)[0] || products[0] || null;
    currentProduct = p;
    let points = null;
    try {
      const pid0 = p ? productId(p) : '';
      if (pid0) points = pickPoints(await c.vibePay.queryQuota({ buyerId: getBuyerId(), outProductId: pid0 }));
    } catch (e) { /* 查询余额失败不阻断商品展示 */ }
    renderProducts(products, points);
  } catch (e) {
    showError('Vibe Pay 暂不可用：' + (e && e.message ? e.message : '未知错误') + '。服务启用后即可购买。', load);
  }
}

async function refreshPoints(btn) {
  const label = btn ? (btn.getAttribute('data-vp-label') || btn.textContent) : '';
  if (btn) { btn.disabled = true; btn.textContent = '刷新中…'; }
  try {
    const c = getClient();
    const pending = readPending();
    if (pending && pending.outRequestNo) {
      try { await c.vibePay.refreshQuota({ buyerId: getBuyerId(), outRequestNo: pending.outRequestNo }); } catch (e) { /* 继续查询余额 */ }
    }
    const q = await c.vibePay.queryQuota({ buyerId: getBuyerId(), outProductId: productId(currentProduct || {}) });
    const points = pickPoints(q);
    const label = document.getElementById('vpPoints');
    if (label) label.textContent = points === null ? '—' : String(points);
    if (points !== null && typeof window.toast === 'function') window.toast('积分余额已刷新', 'success');
  } catch (e) {
    showError('余额查询失败：' + (e && e.message ? e.message : '未知错误'), () => { close(); load(); });
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = label || '刷新余额'; }
  }
}

async function buy(pid, sku, btn) {
  if (busy) return;
  busy = true;
  if (btn) { btn.disabled = true; btn.textContent = '正在创建订单…'; }
  try {
    const c = getClient();
    const buyer = getBuyerId();
    let pending = readPending();
    if (!pending || pending.outProductId !== pid || (pending.skuId || '') !== (sku || '')) {
      pending = { outProductId: pid, skuId: sku || '', outRequestNo: makeId('ai-points'), at: Date.now() };
      writePending(pending);
    }
    // 额度包（QUANTITY）不使用 consultPurchase：按文档先查余额，购买后再以 queryQuota 确认到账。
    // 买断/时长包如后续接入，再按 consultPurchase 的 decision 判断。

    const resp = await c.vibePay.createPurchase({
      outProductId: pid,
      skuId: sku || undefined,
      buyerId: buyer,
      outRequestNo: pending.outRequestNo
    });
    const data = resp && resp.data !== undefined ? resp.data : (resp || {});
    const qr = data.purchaseQrCode || data.qrCode || data.purchaseQrCodeUrl;
    const url = data.purchaseUrl || data.payUrl || data.cashierUrl;
    if (!qr && !url) {
      throw new Error(data.message || '未返回支付入口，请稍后重试');
    }
    render(
      '<div class="vp-card"><div class="vp-row"><b>扫码支付</b><span class="vp-tag">待支付</span></div>' +
      (qr ? '<img class="vp-qr" alt="支付宝支付二维码" src="' + esc(qr) + '">' : '') +
      '<div class="vp-muted">请使用支付宝扫码完成支付；到账后点击“刷新余额”，不要重复下单。</div>' +
      (url ? '<a class="vp-link" href="' + esc(url) + '" target="_blank" rel="noopener">在支付宝中打开</a>' : '') +
      '<button class="vp-primary" type="button" data-vp-refresh data-vp-label="我已支付，刷新余额">我已支付，刷新余额</button>' +
      '<button class="vp-ghost" style="margin-top:8px" type="button" data-vp-back>返回</button></div>'
    );
    body().querySelector('[data-vp-refresh]').addEventListener('click', (e) => refreshPoints(e.currentTarget));
    body().querySelector('[data-vp-back]').addEventListener('click', () => load());
  } catch (e) {
    const msg = e && e.message ? e.message : '未知错误';
    showError('创建订单失败：' + msg + '。若服务尚未启用，请先完成商品配置并启用 Vibe Pay。', () => { close(); load(); });
  } finally {
    busy = false;
  }
}

const api = {
  open: load,
  close,
  reload: load,
  buyerId: getBuyerId,
  listProducts: () => getClient().vibePay.listProducts(),
  consult: (params) => getClient().vibePay.consultPurchase(Object.assign({ buyerId: getBuyerId() }, params || {})),
  queryQuota: (params) => getClient().vibePay.queryQuota(Object.assign({ buyerId: getBuyerId() }, params || {}))
};

window.WeaveFoxPay = api;