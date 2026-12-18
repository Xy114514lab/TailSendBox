"""TailSendBox v3.0 self-contained Web UI (AirDrop/PairDrop/LocalSend inspired, zero external deps)."""
from __future__ import annotations

PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#4f46e5">
<title>TailSendBox</title>
<style>
  :root{
    --bg:#f4f6fb;
    --bg-grad:radial-gradient(circle at 20% 0%,rgba(99,102,241,.11),transparent 42%),radial-gradient(circle at 85% 15%,rgba(14,165,233,.09),transparent 38%),#f4f6fb;
    --surface:rgba(255,255,255,.86);
    --card:#ffffff;
    --subcard:#f8fafc;
    --ink:#0f172a;
    --muted:#64748b;
    --line:#e2e8f0;
    --accent:#4f46e5;
    --accent-soft:rgba(79,70,229,.1);
    --accent2:#0ea5e9;
    --ok:#16a34a;
    --warn:#d97706;
    --bad:#dc2626;
    --shadow:0 8px 30px rgba(15,23,42,.06);
    --shadow-lg:0 16px 40px rgba(79,70,229,.14);
    --radius:18px;
  }
  [data-theme="dark"]{
    --bg:#0b1120;
    --bg-grad:radial-gradient(circle at 20% 0%,rgba(99,102,241,.2),transparent 42%),radial-gradient(circle at 85% 15%,rgba(14,165,233,.14),transparent 38%),#0b1120;
    --surface:rgba(15,23,42,.82);
    --card:#151f32;
    --subcard:#0f172a;
    --ink:#f1f5f9;
    --muted:#94a3b8;
    --line:#243247;
    --accent:#6366f1;
    --accent-soft:rgba(99,102,241,.18);
    --shadow:0 10px 30px rgba(0,0,0,.35);
    --shadow-lg:0 16px 44px rgba(0,0,0,.5);
  }
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html,body{margin:0;padding:0}
  body{
    background:var(--bg-grad); color:var(--ink); min-height:100vh;
    font:14.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
    padding-bottom:calc(92px + env(safe-area-inset-bottom));
    -webkit-font-smoothing:antialiased;
  }
  /* Sticky Glass Topbar */
  .topbar{
    position:sticky;top:0;z-index:60;
    background:var(--surface);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
    border-bottom:1px solid var(--line);
  }
  .topbar-in{
    max-width:980px;margin:0 auto;padding:10px 16px;
    display:flex;align-items:center;gap:12px;justify-content:space-between;
  }
  .brand{display:flex;align-items:center;gap:10px;min-width:0}
  .logo{
    width:34px;height:34px;border-radius:11px;flex:none;
    background:linear-gradient(135deg,#4f46e5,#0ea5e9);
    display:flex;align-items:center;justify-content:center;color:#fff;
    box-shadow:0 4px 12px rgba(79,70,229,.3);
  }
  .brand-txt{min-width:0}
  .brand-txt b{display:block;font-size:15.5px;letter-spacing:-.2px;line-height:1.15}
  .brand-txt small{display:flex;align-items:center;gap:6px;font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .dot{width:7px;height:7px;border-radius:50%;background:var(--ok);flex:none;box-shadow:0 0 0 3px rgba(22,163,74,.2)}
  .dot.off{background:#f87171;box-shadow:0 0 0 3px rgba(248,113,113,.2)}

  /* Desktop Pill Nav */
  .nav-pills{
    display:flex;gap:4px;background:var(--subcard);border:1px solid var(--line);
    padding:4px;border-radius:13px;
  }
  .nav-pill{
    appearance:none;border:0;background:transparent;color:var(--muted);
    padding:7px 13px;border-radius:9px;font-size:13px;font-weight:600;cursor:pointer;
    display:inline-flex;align-items:center;gap:6px;transition:background .16s,color .16s;min-height:34px;
  }
  .nav-pill:hover{color:var(--ink)}
  .nav-pill.active{background:var(--card);color:var(--accent);box-shadow:0 2px 8px rgba(15,23,42,.08)}
  .pill-badge{
    font-size:10.5px;padding:1px 6px;border-radius:999px;background:var(--accent-soft);color:var(--accent);font-weight:700;
  }

  .top-actions{display:flex;align-items:center;gap:6px;flex:none}
  .icon-btn{
    appearance:none;border:1px solid var(--line);background:var(--card);color:var(--ink);
    border-radius:10px;padding:0 10px;height:34px;font-size:12px;font-weight:600;
    cursor:pointer;display:inline-flex;align-items:center;gap:5px;transition:transform .14s,border-color .14s;
  }
  .icon-btn:hover{border-color:var(--accent)}
  .icon-btn:active{transform:scale(.95)}

  /* Main Container */
  .wrap{max-width:980px;margin:0 auto;padding:18px 16px 0}
  .view{display:none;animation:fadeUp .18s ease-out}
  .view.active{display:block}
  @keyframes fadeUp{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}

  /* Cards & Common */
  .card{
    background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
    padding:18px;box-shadow:var(--shadow);margin-bottom:16px;
  }
  .card-head{
    display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:14px;
  }
  .card-title{margin:0;font-size:14px;font-weight:700;display:flex;align-items:center;gap:8px}
  .card-sub{font-size:12px;color:var(--muted);font-weight:500}

  /* Incoming Banner */
  .incoming-banner{
    border:1.5px solid var(--accent);background:linear-gradient(135deg,var(--accent-soft),var(--card));
    border-radius:var(--radius);padding:14px 16px;margin-bottom:16px;display:none;
  }
  .incoming-banner.show{display:block;animation:fadeUp .2s ease-out}

  /* PairDrop / AirDrop Device Stage */
  .stage{
    position:relative;overflow:hidden;border-radius:22px;
    background:var(--card);border:1px solid var(--line);box-shadow:var(--shadow);
    padding:22px 18px 20px;margin-bottom:16px;
  }
  .radar-ring{
    position:absolute;left:50%;top:46%;transform:translate(-50%,-50%);
    border-radius:50%;border:1px solid var(--line);pointer-events:none;opacity:.65;
  }
  .radar-ring.r1{width:240px;height:240px}
  .radar-ring.r2{width:420px;height:420px;opacity:.45}
  .radar-ring.pulse{animation:radarWave 1.4s ease-out 1}
  @keyframes radarWave{
    0%{transform:translate(-50%,-50%) scale(.7);opacity:.65}
    100%{transform:translate(-50%,-50%) scale(1.25);opacity:0}
  }
  .stage-head{
    position:relative;z-index:2;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:16px;
  }
  .stage-bar{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
  .peers-stage{
    position:relative;z-index:2;display:flex;flex-wrap:wrap;justify-content:center;gap:14px;padding:6px 0 4px;
  }
  .peers-stage.grid{
    display:grid;grid-template-columns:repeat(auto-fill,minmax(112px,1fr));justify-items:center;
  }
  .peer-btn{
    appearance:none;border:1.5px solid transparent;background:transparent;color:var(--ink);
    width:112px;padding:10px 6px;border-radius:16px;cursor:pointer;
    display:flex;flex-direction:column;align-items:center;gap:7px;
    transition:transform .16s cubic-bezier(.2,.8,.2,1),background .16s,border-color .16s;
    position:relative;min-height:44px;
  }
  .peer-btn:hover{background:var(--subcard)}
  .peer-btn:active{transform:scale(.94)}
  .peer-btn[aria-pressed="true"]{background:var(--accent-soft);border-color:var(--accent)}
  .peer-btn.drop-hover{background:rgba(14,165,233,.16);border-color:var(--accent2);transform:scale(1.04)}
  .peer-avatar{
    width:56px;height:56px;border-radius:50%;position:relative;padding:3px;
    background:conic-gradient(var(--accent) calc(var(--prog,0) * 1%), var(--line) 0);
    display:flex;align-items:center;justify-content:center;transition:box-shadow .16s;
  }
  .peer-btn[aria-pressed="true"] .peer-avatar{box-shadow:0 6px 18px rgba(79,70,229,.25)}
  .peer-avatar-in{
    width:100%;height:100%;border-radius:50%;background:var(--card);
    display:flex;align-items:center;justify-content:center;color:var(--ink);
  }
  .peer-btn[aria-pressed="true"] .peer-avatar-in{color:var(--accent)}
  .peer-check{
    position:absolute;right:-2px;bottom:-2px;width:20px;height:20px;border-radius:50%;
    background:var(--accent);color:#fff;border:2px solid var(--card);
    display:none;align-items:center;justify-content:center;
  }
  .peer-btn[aria-pressed="true"] .peer-check{display:flex}
  .peer-status-dot{
    position:absolute;left:1px;bottom:1px;width:11px;height:11px;border-radius:50%;
    background:var(--ok);border:2px solid var(--card);
  }
  .peer-status-dot.off{background:#94a3b8}
  .peer-name{
    font-size:12.5px;font-weight:650;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  }
  .peer-meta{font-size:11px;color:var(--muted);line-height:1}

  /* Hero Dropzone */
  .dropzone{
    border:2px dashed var(--line);background:var(--subcard);border-radius:18px;
    padding:26px 16px;text-align:center;cursor:pointer;
    transition:border-color .16s,background .16s,transform .16s;
  }
  .dropzone:hover{border-color:var(--accent)}
  .dropzone.drag{border-color:var(--accent);background:var(--accent-soft);transform:scale(1.008)}
  .drop-icon{
    width:44px;height:44px;border-radius:14px;background:var(--accent-soft);color:var(--accent);
    margin:0 auto 10px;display:flex;align-items:center;justify-content:center;
  }
  .dropzone strong{display:block;font-size:14.5px}
  .dropzone p{margin:5px 0 0;font-size:12.5px;color:var(--muted)}

  .staged-list{display:flex;flex-direction:column;gap:8px;margin-top:12px}
  .staged-item{
    display:flex;align-items:center;justify-content:space-between;gap:10px;
    background:var(--subcard);border:1px solid var(--line);border-radius:12px;padding:9px 12px;
  }
  .staged-name{font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:1}
  .staged-size{font-size:12px;color:var(--muted);flex:none}
  .staged-rm{
    appearance:none;border:0;background:transparent;color:var(--muted);cursor:pointer;
    font-size:16px;line-height:1;padding:4px 6px;border-radius:6px;
  }
  .staged-rm:hover{color:var(--bad);background:rgba(220,38,38,.08)}

  /* Sticky Send Action Bar */
  .send-bar{
    position:fixed;left:50%;bottom:calc(16px + env(safe-area-inset-bottom));
    transform:translateX(-50%) translateY(120%);opacity:0;pointer-events:none;
    z-index:75;width:min(94vw,640px);
    background:var(--card);border:1.5px solid var(--accent);border-radius:16px;
    padding:10px 14px;box-shadow:var(--shadow-lg);
    display:flex;flex-direction:column;gap:8px;
    transition:transform .2s cubic-bezier(.2,.8,.2,1),opacity .2s;
  }
  .send-bar.show{transform:translateX(-50%) translateY(0);opacity:1;pointer-events:auto}
  .send-bar-row{display:flex;align-items:center;justify-content:space-between;gap:10px}
  .send-summary{font-size:13px;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .progress{height:6px;background:var(--line);border-radius:999px;overflow:hidden;display:none}
  .progress.show{display:block}
  .progress-bar{height:100%;width:0%;background:linear-gradient(90deg,var(--accent),var(--accent2));transition:width .1s}

  /* Segmented Control, Buttons, Inputs */
  .seg{
    display:inline-flex;background:var(--subcard);border:1px solid var(--line);
    border-radius:12px;padding:3px;gap:3px;
  }
  .seg-btn{
    appearance:none;border:0;background:transparent;color:var(--muted);
    padding:6px 14px;border-radius:9px;font-size:13px;font-weight:650;cursor:pointer;min-height:34px;
  }
  .seg-btn.active{background:var(--card);color:var(--ink);box-shadow:0 2px 6px rgba(15,23,42,.08)}

  .btn{
    appearance:none;border:1px solid var(--line);background:var(--card);color:var(--ink);
    border-radius:11px;padding:0 13px;min-height:38px;font-size:13px;font-weight:600;
    cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;
    gap:6px;transition:transform .14s,border-color .14s,background .14s;white-space:nowrap;
  }
  .btn:active{transform:scale(.96)}
  .btn:disabled{opacity:.5;cursor:not-allowed}
  .btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  .btn.blue{background:var(--accent2);border-color:var(--accent2);color:#fff}
  .btn.ghost{background:var(--subcard)}
  .btn.danger{color:var(--bad);border-color:rgba(220,38,38,.3);background:rgba(220,38,38,.06)}
  .btn.sm{min-height:32px;padding:0 10px;font-size:12px;border-radius:9px}

  input[type=text],input[type=password],textarea,select{
    background:var(--subcard);color:var(--ink);border:1px solid var(--line);
    border-radius:11px;padding:9px 12px;font:inherit;font-size:13.5px;outline:none;
    transition:border-color .15s;
  }
  input[type=text]:focus,input[type=password]:focus,textarea:focus,select:focus{border-color:var(--accent)}
  textarea{width:100%;resize:vertical;min-height:88px}

  .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
  .chips{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
  .chip{
    appearance:none;border:1px solid var(--line);background:var(--subcard);color:var(--muted);
    padding:5px 11px;border-radius:999px;font-size:12px;font-weight:600;cursor:pointer;min-height:30px;
  }
  .chip.active,.chip:hover{border-color:var(--accent);color:var(--accent);background:var(--accent-soft)}
  .chip.active{background:var(--accent);color:#fff}

  /* List Rows */
  .list{display:flex;flex-direction:column;gap:9px}
  .item{
    background:var(--subcard);border:1px solid var(--line);border-radius:14px;padding:12px 14px;
    display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
  }
  .item-main{min-width:0;flex:1 1 240px}
  .item-name{font-weight:650;font-size:13.8px;word-break:break-all;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
  .item-meta{font-size:12px;color:var(--muted);margin-top:4px;word-break:break-all}
  .badge{
    font-size:10.5px;padding:2px 7px;border-radius:999px;background:var(--accent-soft);
    color:var(--accent);font-weight:700;
  }
  .badge.st-pending{background:rgba(217,119,6,.13);color:var(--warn)}
  .badge.st-sending{background:rgba(14,165,233,.13);color:var(--accent2)}
  .badge.st-delivered,.badge.st-done{background:rgba(22,163,74,.13);color:var(--ok)}
  .badge.st-failed{background:rgba(220,38,38,.13);color:var(--bad)}
  .acts{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
  .note-body{white-space:pre-wrap;word-break:break-word;font-size:13.5px;margin:0}
  .empty{text-align:center;color:var(--muted);padding:28px 12px;font-size:13px}

  /* Auth Card (only shown when server returns 401) */
  .auth-box{display:none}
  .auth-box.show{display:block}

  /* Mobile Bottom Tab Bar */
  .botbar{
    display:none;position:fixed;left:0;right:0;bottom:0;z-index:70;
    background:var(--surface);backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
    border-top:1px solid var(--line);
    padding:6px 8px calc(6px + env(safe-area-inset-bottom));
  }
  .botbar-in{display:grid;grid-template-columns:repeat(4,1fr);gap:4px;max-width:560px;margin:0 auto}
  .bot-tab{
    appearance:none;border:0;background:transparent;color:var(--muted);
    display:flex;flex-direction:column;align-items:center;justify-content:center;gap:3px;
    min-height:46px;border-radius:11px;font-size:11px;font-weight:650;cursor:pointer;position:relative;
  }
  .bot-tab.active{color:var(--accent);background:var(--accent-soft)}
  .bot-badge{
    position:absolute;top:4px;right:calc(50% - 22px);
    font-size:9.5px;min-width:16px;height:16px;padding:0 4px;border-radius:999px;
    background:var(--accent);color:#fff;display:none;align-items:center;justify-content:center;font-weight:700;
  }
  .bot-badge.show{display:flex}

  /* Modal & Toast */
  .modal-bg{
    position:fixed;inset:0;background:rgba(15,23,42,.66);display:none;
    align-items:center;justify-content:center;padding:16px;z-index:120;backdrop-filter:blur(4px);
  }
  .modal-bg.open{display:flex}
  .modal{
    background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:20px;
    max-width:min(92vw,760px);max-height:90vh;width:100%;padding:16px;
    display:flex;flex-direction:column;gap:12px;box-shadow:var(--shadow-lg);
  }
  .modal-head{display:flex;justify-content:space-between;align-items:center;gap:8px}
  .modal-head b{font-size:14.5px;word-break:break-all}
  .modal-body{overflow:auto;text-align:center}
  .modal-body img{max-width:100%;max-height:68vh;border-radius:10px}
  .modal-body iframe{width:100%;height:68vh;border:1px solid var(--line);border-radius:10px;background:#fff}
  .modal-body video,.modal-body audio{max-width:100%;max-height:68vh}
  .qr-img{width:236px;height:236px;border-radius:14px;border:1px solid var(--line);background:#fff;padding:8px}

  .toast{
    position:fixed;left:50%;bottom:calc(82px + env(safe-area-inset-bottom));
    transform:translateX(-50%) translateY(24px);
    background:#0f172a;color:#fff;padding:10px 16px;border-radius:999px;font-size:13px;font-weight:500;
    opacity:0;pointer-events:none;transition:transform .2s,opacity .2s;z-index:150;max-width:90vw;text-align:center;
    box-shadow:0 10px 28px rgba(0,0,0,.28);
  }
  .toast.show{opacity:1;transform:translateX(-50%) translateY(0)}

  @media(max-width:720px){
    .nav-pills{display:none}
    .botbar{display:block}
    body{padding-bottom:calc(146px + env(safe-area-inset-bottom))}
    .send-bar{bottom:calc(68px + env(safe-area-inset-bottom))}
    .toast{bottom:calc(132px + env(safe-area-inset-bottom))}
  }
  @media(prefers-reduced-motion:reduce){
    *{animation:none !important;transition:none !important}
  }
</style>
</head>
<body>

<header class="topbar">
  <div class="topbar-in">
    <div class="brand">
      <div class="logo" aria-hidden="true">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="m22 2-7 20-4-9-9-4 20-7z"/></svg>
      </div>
      <div class="brand-txt">
        <b>TailSendBox</b>
        <small><span class="dot" id="pulse"></span><span id="hostBadge">—</span></small>
      </div>
    </div>

    <nav class="nav-pills" id="topNav" aria-label="Primary">
      <button class="nav-pill active" data-tab="send"><span data-i18n="navSend">发送</span></button>
      <button class="nav-pill" data-tab="transfers"><span data-i18n="navTransfers">传输</span><span class="pill-badge" id="navTransCount">0</span></button>
      <button class="nav-pill" data-tab="search"><span data-i18n="navSearch">检索</span></button>
      <button class="nav-pill" data-tab="clipboard"><span data-i18n="navClip">剪贴板</span></button>
    </nav>

    <div class="top-actions">
      <button class="icon-btn" id="serverQrBtn" title="QR">QR</button>
      <button class="icon-btn" id="langBtn" aria-label="Language">自动</button>
      <button class="icon-btn" id="themeBtn" aria-label="Theme">◐</button>
    </div>
  </div>
</header>

<main class="wrap">
  <!-- Auth Box (hidden unless server returns 401) -->
  <section class="card auth-box" id="authBox">
    <div class="card-head">
      <h2 class="card-title" data-i18n="authTitle">需要访问口令</h2>
    </div>
    <div class="row">
      <input type="password" id="tokenInput" style="flex:1" data-i18n-ph="authPh" placeholder="输入 auth_token">
      <button class="btn primary" id="tokenSave" data-i18n="unlock">解锁</button>
    </div>
  </section>

  <!-- Incoming For Me Banner -->
  <section class="incoming-banner" id="incomingSec">
    <div class="card-head" style="margin-bottom:10px">
      <h2 class="card-title"><span data-i18n="incomingTitle">发给我的文件</span> <span class="badge" id="incomingCount">0</span></h2>
    </div>
    <div class="list" id="incomingList"></div>
  </section>

  <!-- VIEW 1: SEND (AirDrop / PairDrop Stage) -->
  <section class="view active" id="view-send">
    <div class="stage">
      <div class="radar-ring r1" id="radar1"></div>
      <div class="radar-ring r2" id="radar2"></div>
      <div class="stage-head">
        <div>
          <h2 class="card-title" data-i18n="stageTitle">选择接收设备</h2>
          <span class="card-sub" id="devCount">—</span>
        </div>
        <div class="stage-bar">
          <button class="btn ghost sm" type="button" id="pickAllBtn" data-i18n="pickAll">全选其余</button>
          <button class="btn ghost sm" type="button" id="pickClearBtn" data-i18n="pickClear">清空</button>
          <button class="btn ghost sm" type="button" id="copyUrlBtn" data-i18n="copyUrl">复制地址</button>
        </div>
      </div>
      <div class="peers-stage" id="peersStage"></div>
    </div>

    <div class="card">
      <div class="dropzone" id="dropzone">
        <div class="drop-icon" aria-hidden="true">
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
        </div>
        <strong data-i18n="dropTitle">点击选择、拖放文件，或按 Ctrl+V 粘贴截图</strong>
        <p id="upHint"></p>
        <input type="file" id="upFile" multiple style="display:none">
      </div>
      <div class="staged-list" id="stagedList"></div>
    </div>
  </section>

  <!-- VIEW 2: TRANSFERS (Queue + PC Inbox) -->
  <section class="view" id="view-transfers">
    <div class="card">
      <div class="card-head">
        <div class="seg" id="transSeg">
          <button class="seg-btn active" data-sub="queue"><span data-i18n="queueTitle">发送队列</span> <small id="queueNum">0</small></button>
          <button class="seg-btn" data-sub="inbox"><span data-i18n="inboxTitle">电脑收件箱</span> <small id="inboxNum">0</small></button>
        </div>
        <div class="row" id="queueTools">
          <button class="btn ghost sm" id="clearDoneBtn" data-i18n="clearDone">清理已完成</button>
        </div>
        <div class="row" id="inboxTools" style="display:none">
          <button class="btn ghost sm" id="tdRecvBtn" data-i18n="taildropRecv">拉取 Taildrop</button>
          <a class="btn ghost sm" href="/api/inbox/zip" data-i18n="inboxZip">打包 ZIP</a>
        </div>
      </div>

      <div id="subQueue">
        <div class="row" style="margin-bottom:12px;justify-content:space-between">
          <div class="chips" id="tabs">
            <button class="chip active" data-filter="all" data-i18n="tabAll">全部</button>
            <button class="chip" data-filter="pending" data-i18n="tabPending">待发送</button>
            <button class="chip" data-filter="delivered" data-i18n="tabDelivered">已送达</button>
            <button class="chip" data-filter="failed" data-i18n="tabFailed">失败</button>
          </div>
          <input type="text" id="searchInput" style="min-width:180px;flex:0 1 240px" data-i18n-ph="searchPh" placeholder="筛选文件名或设备…">
        </div>
        <div class="list" id="files"></div>
      </div>

      <div id="subInbox" style="display:none">
        <div class="list" id="inbox"></div>
      </div>
    </div>
  </section>

  <!-- VIEW 3: REMOTE FILE SEARCH -->
  <section class="view" id="view-search">
    <div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title" data-i18n="remoteSearchTitle">远程设备文件检索</h2>
          <span class="card-sub" id="rsMeta"></span>
        </div>
        <button class="btn ghost sm" id="rsReindexBtn" data-i18n="reindex">刷新索引</button>
      </div>
      <div class="row" style="margin-bottom:10px">
        <input type="text" id="rsQuery" style="flex:2;min-width:180px" data-i18n-ph="rsQueryPh" placeholder="搜索电脑文件（支持 size>10mb / days:7 / path:目录）…">
        <select id="rsRoot"></select>
        <select id="rsSort">
          <option value="mtime" data-i18n="sortMtime">最新</option>
          <option value="size" data-i18n="sortSize">最大</option>
          <option value="name" data-i18n="sortName">名称</option>
        </select>
        <button class="btn primary" id="rsBtn" data-i18n="searchBtn">检索</button>
      </div>
      <div class="chips" id="rsChips" style="margin-bottom:14px">
        <button class="chip" data-rs-chip="days:7" data-i18n="chip7d">最近 7 天</button>
        <button class="chip" data-rs-chip="ext:png,jpg,jpeg,webp,gif" data-i18n="chipImg">图片</button>
        <button class="chip" data-rs-chip="ext:mp4,mkv,webm,mov" data-i18n="chipVid">视频</button>
        <button class="chip" data-rs-chip="ext:pdf" data-i18n="chipPdf">PDF</button>
        <button class="chip" data-rs-chip="size>10mb" data-i18n="chipBig">大文件 &gt;10MB</button>
        <button class="chip" data-rs-chip="" data-i18n="chipReset">重置</button>
      </div>
      <div class="list" id="rsList"></div>
    </div>
  </section>

  <!-- VIEW 4: CLIPBOARD -->
  <section class="view" id="view-clipboard">
    <div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title" data-i18n="clipTitle">共享剪贴板 / 文本快传</h2>
          <span class="card-sub" data-i18n="clipSub">PC 与手机互传链接、命令与片段</span>
        </div>
      </div>
      <textarea id="noteInput" data-i18n-ph="notePh" placeholder="粘贴链接、命令或文本…"></textarea>
      <div class="row" style="margin-top:10px">
        <button class="btn primary" id="noteSaveBtn" data-i18n="saveNote">保存文本</button>
        <button class="btn blue" id="notePushBtn" data-i18n="savePushNote">保存并推 LocalSend</button>
      </div>
    </div>
    <div class="card">
      <div class="card-head">
        <h2 class="card-title"><span data-i18n="notesTitle">历史记录</span> <span class="badge" id="noteCount">0</span></h2>
      </div>
      <div class="list" id="notes"></div>
    </div>
  </section>
</main>

<!-- Sticky Send Bar (shown when files are staged) -->
<div class="send-bar" id="sendBar">
  <div class="send-bar-row">
    <div class="send-summary" id="sendSummary">—</div>
    <button class="btn primary" id="upBtn" data-i18n="uploadBtn">立即发送</button>
  </div>
  <div class="progress" id="upProgWrap"><div class="progress-bar" id="upProgBar"></div></div>
</div>

<!-- Mobile Bottom Navigation -->
<nav class="botbar" id="botNav" aria-label="Mobile Navigation">
  <div class="botbar-in">
    <button class="bot-tab active" data-tab="send">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2 11 13"/><path d="m22 2-7 20-4-9-9-4 20-7z"/></svg>
      <span data-i18n="navSend">发送</span>
    </button>
    <button class="bot-tab" data-tab="transfers">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
      <span data-i18n="navTransfers">传输</span>
      <span class="bot-badge" id="botTransBadge">0</span>
    </button>
    <button class="bot-tab" data-tab="search">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
      <span data-i18n="navSearch">检索</span>
    </button>
    <button class="bot-tab" data-tab="clipboard">
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
      <span data-i18n="navClip">剪贴板</span>
    </button>
  </div>
</nav>

<!-- Modal -->
<div class="modal-bg" id="modalBg" role="dialog" aria-modal="true">
  <div class="modal">
    <div class="modal-head">
      <b id="modalTitle">Preview</b>
      <button class="btn ghost sm" id="modalClose" data-i18n="close">关闭</button>
    </div>
    <div class="modal-body" id="modalBody"></div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
(function(){
  'use strict';
  var $=function(id){return document.getElementById(id);};
  var state={
    tab:'send', sub:'queue', filter:'all', query:'',
    status:{}, files:[], incoming:[], notes:[], inbox:[],
    picked:null, uploading:false, peerProg:{}, prevPeerCount:0
  };
  var selectedFiles=[];

  var I18N={
    zh:{
      pageTitle:'TailSendBox · Tailscale 跨设备传输中心',
      navSend:'发送', navTransfers:'传输', navSearch:'检索', navClip:'剪贴板',
      authTitle:'需要访问口令', authPh:'输入 config.json 中的 auth_token', unlock:'解锁',
      incomingTitle:'发给我的文件', incomingFrom:'来自', confirmRecv:'确认收到',
      stageTitle:'选择接收设备', pickAll:'全选其余', pickClear:'清空', copyUrl:'复制地址',
      dropTitle:'点击选择、拖放文件，或按 Ctrl+V 粘贴截图',
      dropHint:'支持多文件流式上传，也可直接拖到上方某个设备气泡上',
      uploadBtn:'立即发送', pickHostPc:'电脑收件箱',
      noPeers:'等待设备 · 在另一台设备打开本页或扫码', showQrBtn:'扫码连接',
      summaryFmt:function(f,d){return f+' 个文件 · '+d+' 台设备';},
      uploadingFmt:function(i,t,pct,spd){return '正在上传 ['+i+'/'+t+'] · '+pct+'% ('+spd+')';},
      queueTitle:'发送队列', inboxTitle:'电脑收件箱', clearDone:'清理已完成',
      taildropRecv:'拉取 Taildrop', inboxZip:'打包 ZIP',
      tabAll:'全部', tabPending:'待发送', tabDelivered:'已送达', tabFailed:'失败',
      searchPh:'筛选文件名或设备…',
      remoteSearchTitle:'远程设备文件检索', reindex:'刷新索引',
      rsQueryPh:'搜索电脑文件（支持 size>10mb / days:7 / path:目录）…',
      sortMtime:'最新', sortSize:'最大', sortName:'名称', searchBtn:'检索',
      chip7d:'最近 7 天', chipImg:'图片', chipVid:'视频', chipPdf:'PDF', chipBig:'大文件 >10MB', chipReset:'重置',
      rsEmpty:'输入关键词或点击上方快捷标签开始检索', rsNoMatch:'未检索到匹配文件', rsAllRoots:'全部目录',
      rsMetaFmt:function(m,tot){return '命中 '+m+' / 已索引 '+tot+' 个文件';},
      rsPush:'推送到设备', rsReindexed:function(n){return '索引已更新（'+n+' 个文件）';},
      rsQueued:'已加入发送队列',
      clipTitle:'共享剪贴板 / 文本快传', clipSub:'PC 与手机互传链接、命令与片段',
      notePh:'粘贴链接、命令或文本…', saveNote:'保存文本', savePushNote:'保存并推 LocalSend',
      notesTitle:'历史记录', close:'关闭', qrTitle:'扫码打开',
      online:'在线', offline:'离线', onlineRatio:function(a,b){return a+'/'+b+' 台设备在线';},
      status:{pending:'等待中',sending:'发送中',delivered:'已送达',done:'已完成',failed:'失败'},
      noFiles:'暂无传输记录', noNotes:'暂无剪贴板记录', noInbox:'收件箱为空',
      target:'目标', attempts:'尝试', downloads:'下载',
      download:'下载', preview:'预览', copyLink:'复制链接', pushLs:'LocalSend', pushTd:'Taildrop',
      retry:'重试', markDone:'完成', del:'删除', copy:'复制', qr:'QR',
      toastCopied:'已复制', toastNeedAuth:'需要访问口令', toastSelectFirst:'请先选择文件',
      toastNeedTarget:'请至少选择一个目标设备', toastEnterNote:'请先输入文本',
      toastPasted:function(n){return '已暂存 '+n+' 个粘贴文件';},
      toastSkipEmpty:function(name){return '已跳过空文件：'+name;},
      toastDropPeer:function(name,n){return '已暂存 '+n+' 个文件，目标已锁定为 '+name;},
      toastWorking:'处理中…', toastDone:'操作完成', toastFail:'失败：',
      toastSavedNote:'文本已保存', toastSavedPush:'已保存并推送',
      toastUploadDone:function(ok,fail){return '传输提交完成：成功 '+ok+'，失败 '+fail;},
      toastTdPull:'正在拉取 Taildrop…', toastTdGot:function(n){return '收到 '+n+' 个 Taildrop 文件';},
      toastTdEmpty:'Taildrop 收件箱为空', toastCleared:function(n){return '已清理 '+n+' 条记录';},
      confirmDelTask:'确定删除该任务？', confirmDelInbox:'确定删除该收件箱文件？', confirmClearDone:'清理所有已完成记录？',
      langLabel:{auto:'自动',zh:'中文',en:'EN'}
    },
    en:{
      pageTitle:'TailSendBox · Tailscale Transfer Hub',
      navSend:'Send', navTransfers:'Transfers', navSearch:'Search', navClip:'Clipboard',
      authTitle:'Authentication Required', authPh:'Enter auth_token from config.json', unlock:'Unlock',
      incomingTitle:'Incoming for Me', incomingFrom:'From', confirmRecv:'Confirm Received',
      stageTitle:'Choose Recipient Devices', pickAll:'Select All', pickClear:'Clear', copyUrl:'Copy URL',
      dropTitle:'Click, drop files here, or press Ctrl+V to paste screenshots',
      dropHint:'Streaming upload · Or drag files directly onto any device bubble above',
      uploadBtn:'Send Now', pickHostPc:'Host PC Inbox',
      noPeers:'Waiting for devices · Open this page or scan QR on another device', showQrBtn:'Show QR',
      summaryFmt:function(f,d){return f+' file(s) · '+d+' device(s)';},
      uploadingFmt:function(i,t,pct,spd){return 'Uploading ['+i+'/'+t+'] · '+pct+'% ('+spd+')';},
      queueTitle:'Queue', inboxTitle:'PC Inbox', clearDone:'Clear Done',
      taildropRecv:'Pull Taildrop', inboxZip:'Download ZIP',
      tabAll:'All', tabPending:'Pending', tabDelivered:'Delivered', tabFailed:'Failed',
      searchPh:'Filter filename or device…',
      remoteSearchTitle:'Remote File Search', reindex:'Reindex',
      rsQueryPh:'Search PC files (size>10mb / days:7 / path:dir)…',
      sortMtime:'Newest', sortSize:'Largest', sortName:'Name', searchBtn:'Search',
      chip7d:'Last 7d', chipImg:'Images', chipVid:'Videos', chipPdf:'PDF', chipBig:'Large >10MB', chipReset:'Reset',
      rsEmpty:'Type keywords or tap a quick filter above', rsNoMatch:'No matching files', rsAllRoots:'All folders',
      rsMetaFmt:function(m,tot){return m+' matched / '+tot+' indexed';},
      rsPush:'Push to Device', rsReindexed:function(n){return 'Reindexed ('+n+' files)';},
      rsQueued:'Added to queue',
      clipTitle:'Shared Clipboard', clipSub:'Share links, commands & snippets across devices',
      notePh:'Paste a link, command or note…', saveNote:'Save Text', savePushNote:'Save & Push LocalSend',
      notesTitle:'History', close:'Close', qrTitle:'Scan QR Code',
      online:'Online', offline:'Offline', onlineRatio:function(a,b){return a+'/'+b+' online';},
      status:{pending:'Pending',sending:'Sending',delivered:'Delivered',done:'Done',failed:'Failed'},
      noFiles:'No transfer records', noNotes:'No clipboard notes yet', noInbox:'Inbox is empty',
      target:'Target', attempts:'Tries', downloads:'DL',
      download:'Download', preview:'Preview', copyLink:'Copy', pushLs:'LocalSend', pushTd:'Taildrop',
      retry:'Retry', markDone:'Done', del:'Delete', copy:'Copy', qr:'QR',
      toastCopied:'Copied', toastNeedAuth:'Auth required', toastSelectFirst:'Select files first',
      toastNeedTarget:'Select at least one recipient device', toastEnterNote:'Enter text first',
      toastPasted:function(n){return 'Staged '+n+' pasted file(s)';},
      toastSkipEmpty:function(name){return 'Skipped empty file: '+name;},
      toastDropPeer:function(name,n){return 'Staged '+n+' file(s) for '+name;},
      toastWorking:'Working…', toastDone:'Done', toastFail:'Failed: ',
      toastSavedNote:'Saved', toastSavedPush:'Saved & pushed',
      toastUploadDone:function(ok,fail){return 'Submitted: '+ok+' ok, '+fail+' failed';},
      toastTdPull:'Pulling Taildrop…', toastTdGot:function(n){return 'Received '+n+' file(s)';},
      toastTdEmpty:'Taildrop inbox is empty', toastCleared:function(n){return 'Cleared '+n+' record(s)';},
      confirmDelTask:'Delete this task?', confirmDelInbox:'Delete this inbox file?', confirmClearDone:'Clear completed records?',
      langLabel:{auto:'Auto',zh:'中文',en:'EN'}
    }
  };

  var PREVIEW_EXTS={png:'img',jpg:'img',jpeg:'img',gif:'img',webp:'img',bmp:'img',
    pdf:'frame',txt:'frame',md:'frame',json:'frame',log:'frame',csv:'frame',
    mp4:'video',webm:'video',mov:'video',mp3:'audio',wav:'audio',ogg:'audio',m4a:'audio'};
  function previewKind(name){
    var m=String(name||'').toLowerCase().match(/\.([a-z0-9]+)$/);
    return m?(PREVIEW_EXTS[m[1]]||''):'';
  }

  function deviceSvg(os,isSelf){
    var s=String(os||'').toLowerCase();
    if(isSelf||s.indexOf('win')>=0||s.indexOf('mac')>=0||s.indexOf('linux')>=0){
      return '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>';
    }
    return '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg>';
  }

  function resolveLang(pref){
    if(pref==='zh'||pref==='en')return pref;
    var list=(navigator.languages&&navigator.languages.length)?navigator.languages:[navigator.language||'en'];
    for(var i=0;i<list.length;i++){if(String(list[i]||'').toLowerCase().indexOf('zh')===0)return 'zh';}
    return 'en';
  }
  var langPref=localStorage.getItem('tsb_lang')||'auto';
  if(['auto','zh','en'].indexOf(langPref)<0)langPref='auto';
  var curLang=resolveLang(langPref);
  function T(){return I18N[curLang];}

  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
  function fmtSize(n){n=Number(n)||0;if(n<1024)return n+' B';
    var u=['KB','MB','GB','TB'],i=-1;do{n/=1024;i++;}while(n>=1024&&i<u.length-1);
    return n.toFixed(n>=10?1:2)+' '+u[i];}
  function fmtTime(t){if(!t)return '—';var d=new Date(t*1000);
    return isNaN(d.getTime())?'—':d.toLocaleString(curLang==='zh'?'zh-CN':'en-US',{hour12:false});}
  function toast(msg){var el=$('toast');el.textContent=msg;el.classList.add('show');
    clearTimeout(toast._t);toast._t=setTimeout(function(){el.classList.remove('show');},2400);}
  function copyText(text){
    if(navigator.clipboard&&navigator.clipboard.writeText)return navigator.clipboard.writeText(text);
    var ta=document.createElement('textarea');ta.value=text;ta.style.position='fixed';
    ta.style.opacity='0';document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');}finally{document.body.removeChild(ta);}
    return Promise.resolve();
  }

  // Tabs
  function switchTab(tab){
    state.tab=tab;
    Array.prototype.forEach.call(document.querySelectorAll('.view'),function(v){
      v.classList.toggle('active',v.id==='view-'+tab);
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-tab]'),function(b){
      b.classList.toggle('active',b.getAttribute('data-tab')===tab);
    });
    updateSendBar();
    if(tab==='search'&&!rsState.loaded)runSearch();
  }
  $('topNav').addEventListener('click',function(e){var b=e.target.closest('[data-tab]');if(b)switchTab(b.getAttribute('data-tab'));});
  $('botNav').addEventListener('click',function(e){var b=e.target.closest('[data-tab]');if(b)switchTab(b.getAttribute('data-tab'));});

  $('transSeg').addEventListener('click',function(e){
    var b=e.target.closest('[data-sub]');if(!b)return;
    state.sub=b.getAttribute('data-sub');
    Array.prototype.forEach.call($('transSeg').querySelectorAll('.seg-btn'),function(x){x.classList.toggle('active',x===b);});
    $('subQueue').style.display=state.sub==='queue'?'block':'none';
    $('subInbox').style.display=state.sub==='inbox'?'block':'none';
    $('queueTools').style.display=state.sub==='queue'?'flex':'none';
    $('inboxTools').style.display=state.sub==='inbox'?'flex':'none';
  });

  // Theme & Lang
  var savedTheme=localStorage.getItem('tsb_theme')||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light');
  document.documentElement.setAttribute('data-theme',savedTheme);
  $('themeBtn').addEventListener('click',function(){
    var next=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';
    document.documentElement.setAttribute('data-theme',next);
    try{localStorage.setItem('tsb_theme',next);}catch(e){}
  });
  $('langBtn').addEventListener('click',function(){
    var order=['auto','zh','en'];
    langPref=order[(order.indexOf(langPref)+1)%order.length];
    try{localStorage.setItem('tsb_lang',langPref);}catch(e){}
    applyLang();
  });

  function applyLang(){
    curLang=resolveLang(langPref);
    var d=T();
    document.documentElement.lang=curLang==='zh'?'zh-CN':'en';
    document.title=d.pageTitle;
    $('langBtn').textContent=d.langLabel[langPref];
    Array.prototype.forEach.call(document.querySelectorAll('[data-i18n]'),function(el){
      var k=el.getAttribute('data-i18n');if(d[k])el.textContent=d[k];
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-i18n-ph]'),function(el){
      var k=el.getAttribute('data-i18n-ph');if(d[k])el.placeholder=d[k];
    });
    if(!state.uploading)$('upHint').textContent=d.dropHint;
    renderAll();
  }

  // Modal
  function openModal(title,html){$('modalTitle').textContent=title;$('modalBody').innerHTML=html;$('modalBg').classList.add('open');}
  function closeModal(){$('modalBg').classList.remove('open');$('modalBody').innerHTML='';}
  $('modalClose').addEventListener('click',closeModal);
  $('modalBg').addEventListener('click',function(e){if(e.target===this)closeModal();});
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeModal();});
  function showQr(url){
    openModal(T().qrTitle,'<img class="qr-img" src="/api/qr?text='+encodeURIComponent(url)+'" alt="QR"><div class="item-meta" style="margin-top:10px">'+esc(url)+'</div>');
  }
  function showPreview(name,url){
    var kind=previewKind(name),src=url+(url.indexOf('?')>=0?'&':'?')+'inline=1';
    if(kind==='img')openModal(name,'<img src="'+esc(src)+'" alt="'+esc(name)+'">');
    else if(kind==='video')openModal(name,'<video controls autoplay src="'+esc(src)+'"></video>');
    else if(kind==='audio')openModal(name,'<audio controls autoplay src="'+esc(src)+'"></audio>');
    else openModal(name,'<iframe src="'+esc(src)+'" sandbox=""></iframe>');
  }

  // API
  function api(url,opts){
    opts=opts||{};
    return fetch(url,opts).then(function(r){
      if(r.status===401){$('authBox').classList.add('show');throw new Error(T().toastNeedAuth);}
      $('authBox').classList.remove('show');
      return r.json().catch(function(){return {};}).then(function(j){
        if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j;
      });
    });
  }
  $('tokenSave').addEventListener('click',function(){
    var v=$('tokenInput').value.trim();if(!v)return;
    api('/api/login',{method:'POST',headers:{'Authorization':'Bearer '+v}})
      .then(function(){$('tokenInput').value='';poll();})
      .catch(function(err){toast(T().toastFail+err.message);});
  });

  $('serverQrBtn').addEventListener('click',function(){
    showQr((state.status&&state.status.server_url)||location.origin);
  });
  $('copyUrlBtn').addEventListener('click',function(){
    var u=(state.status&&state.status.server_url)||location.origin;
    copyText(u).then(function(){toast(T().toastCopied+': '+u);});
  });

  // Peers Stage
  function availableTargets(){
    var s=state.status||{},caller=s.caller||{},devs=s.devices||[],self=s.self||{};
    var cip=String(caller.ip4||''),cn=String(caller.name||'').toLowerCase(),ch=String(caller.hostname||'').toLowerCase();
    var out=[];
    if(!caller.is_self){
      out.push({id:'__self__',name:self.hostname||T().pickHostPc,meta:T().pickHostPc,os:self.os||'windows',online:true,isSelf:true});
    }
    devs.forEach(function(dev){
      var name=String(dev.name||dev.hostname||'');if(!name)return;
      if((cip&&dev.ip4===cip)||(cn&&name.toLowerCase()===cn)||(ch&&String(dev.hostname||'').toLowerCase()===ch))return;
      out.push({id:name,name:name,meta:dev.os||(dev.online?T().online:T().offline),os:dev.os||'',online:!!dev.online,isSelf:false});
    });
    return out;
  }

  function selectedTargetList(){
    var map=state.picked||{};
    return Object.keys(map).filter(function(k){return map[k];});
  }

  function renderStage(){
    var d=T(),s=state.status||{},self=s.self||{};
    $('pulse').className='dot'+(self.online?'':' off');
    $('hostBadge').textContent=self.ip4?(self.hostname+' · '+self.ip4):location.host;
    var opts=availableTargets();
    if(opts.length>state.prevPeerCount){
      $('radar1').classList.remove('pulse');void $('radar1').offsetWidth;$('radar1').classList.add('pulse');
    }
    state.prevPeerCount=opts.length;

    if(state.picked===null){
      state.picked={};
      opts.forEach(function(o){if(o.online)state.picked[o.id]=true;});
    }
    var onlineN=opts.filter(function(o){return o.online;}).length;
    $('devCount').textContent=d.onlineRatio(onlineN,opts.length);
    var box=$('peersStage');
    box.className='peers-stage'+(opts.length>6?' grid':'');
    if(!opts.length){
      box.innerHTML='<div class="empty"><div>'+esc(d.noPeers)+'</div><div style="margin-top:10px"><button class="btn primary sm" id="emptyQrBtn">'+esc(d.showQrBtn)+'</button></div></div>';
      var qb=$('emptyQrBtn');if(qb)qb.onclick=function(){showQr((state.status&&state.status.server_url)||location.origin);};
      return;
    }
    box.innerHTML=opts.map(function(o){
      var pressed=state.picked[o.id]?'true':'false';
      var prog=state.peerProg[o.id]||0;
      return '<button type="button" class="peer-btn" data-peer-id="'+esc(o.id)+'" data-peer-name="'+esc(o.name)+'" aria-pressed="'+pressed+'">'
        +'<div class="peer-avatar" style="--prog:'+prog+'">'
        +'<div class="peer-avatar-in">'+deviceSvg(o.os,o.isSelf)+'</div>'
        +'<span class="peer-status-dot'+(o.online?'':' off')+'"></span>'
        +'<span class="peer-check"><svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg></span>'
        +'</div>'
        +'<span class="peer-name">'+esc(o.name)+'</span>'
        +'<span class="peer-meta">'+esc(o.meta)+'</span>'
        +'</button>';
    }).join('');
    updateSendBar();
  }

  $('peersStage').addEventListener('click',function(e){
    var b=e.target.closest('button[data-peer-id]');if(!b)return;
    var id=b.getAttribute('data-peer-id');
    if(!state.picked)state.picked={};
    state.picked[id]=!state.picked[id];
    renderStage();
  });
  // Drag onto a specific device bubble
  $('peersStage').addEventListener('dragover',function(e){
    var b=e.target.closest('button[data-peer-id]');if(!b)return;
    e.preventDefault();b.classList.add('drop-hover');
  });
  $('peersStage').addEventListener('dragleave',function(e){
    var b=e.target.closest('button[data-peer-id]');if(b)b.classList.remove('drop-hover');
  });
  $('peersStage').addEventListener('drop',function(e){
    var b=e.target.closest('button[data-peer-id]');if(!b)return;
    e.preventDefault();b.classList.remove('drop-hover');
    var files=Array.prototype.slice.call(e.dataTransfer.files||[]);
    if(!files.length)return;
    var id=b.getAttribute('data-peer-id'),name=b.getAttribute('data-peer-name');
    state.picked={};state.picked[id]=true;
    stageFiles(files);
    renderStage();
    toast(T().toastDropPeer(name,files.length));
  });

  $('pickAllBtn').addEventListener('click',function(){
    state.picked={};availableTargets().forEach(function(o){state.picked[o.id]=true;});renderStage();
  });
  $('pickClearBtn').addEventListener('click',function(){state.picked={};renderStage();});

  // Staged files & Sticky Send Bar
  var fileProg={};
  function stageFiles(files){
    files.forEach(function(f){
      if(!f||!f.size){toast(T().toastSkipEmpty(f?f.name:'file'));return;}
      selectedFiles.push(f);
    });
    renderStaged();
  }
  function renderStaged(){
    $('stagedList').innerHTML=selectedFiles.map(function(f,i){
      var st=fileProg[i];
      var badge=st!=null?'<span class="badge">'+(st==='ok'?'✓':(st==='fail'?'✗':st+'%'))+'</span>':'';
      var rm=state.uploading?'':'<button type="button" class="staged-rm" data-rm-idx="'+i+'" aria-label="Remove">×</button>';
      return '<div class="staged-item"><span class="staged-name">'+esc(f.name)+'</span>'
        +badge+'<span class="staged-size">'+fmtSize(f.size)+'</span>'+rm+'</div>';
    }).join('');
    updateSendBar();
  }
  $('stagedList').addEventListener('click',function(e){
    var b=e.target.closest('button[data-rm-idx]');if(!b)return;
    selectedFiles.splice(Number(b.getAttribute('data-rm-idx')),1);
    renderStaged();
  });
  function updateSendBar(){
    var show=state.tab==='send'&&(selectedFiles.length>0||state.uploading);
    $('sendBar').classList.toggle('show',show);
    if(!state.uploading){
      $('sendSummary').textContent=T().summaryFmt(selectedFiles.length,selectedTargetList().length);
    }
  }

  // Dropzone & Paste
  var dz=$('dropzone'),upFile=$('upFile'),dragDepth=0;
  dz.addEventListener('click',function(){upFile.click();});
  dz.addEventListener('dragenter',function(e){e.preventDefault();dragDepth++;dz.classList.add('drag');});
  dz.addEventListener('dragover',function(e){e.preventDefault();});
  dz.addEventListener('dragleave',function(){dragDepth=Math.max(0,dragDepth-1);if(!dragDepth)dz.classList.remove('drag');});
  dz.addEventListener('drop',function(e){
    e.preventDefault();dragDepth=0;dz.classList.remove('drag');
    var files=Array.prototype.slice.call(e.dataTransfer.files||[]);
    if(files.length)stageFiles(files);
  });
  upFile.addEventListener('change',function(){
    var files=Array.prototype.slice.call(upFile.files||[]);
    if(files.length)stageFiles(files);
    upFile.value='';
  });
  document.addEventListener('paste',function(e){
    if($('modalBg').classList.contains('open'))return;
    var el=document.activeElement;
    if(el&&(el.tagName==='INPUT'||el.tagName==='TEXTAREA'||el.isContentEditable))return;
    var cd=e.clipboardData;if(!cd||!cd.files||!cd.files.length)return;
    var files=Array.prototype.slice.call(cd.files);
    stageFiles(files);
    if(state.tab!=='send')switchTab('send');
    toast(T().toastPasted(files.length));
  });

  function uploadOne(file,idx,total,targets){
    return new Promise(function(resolve){
      var xhr=new XMLHttpRequest(),start=Date.now();
      var q='?name='+encodeURIComponent(file.name||'pasted.bin');
      if(targets&&targets.length)q+='&targets='+encodeURIComponent(targets.join(','));
      xhr.open('POST','/api/upload'+q,true);
      xhr.setRequestHeader('Content-Type','application/octet-stream');
      xhr.upload.onprogress=function(ev){
        if(ev.lengthComputable){
          var pct=Math.round((ev.loaded/ev.total)*100);
          var spd=fmtSize(ev.loaded/Math.max(0.1,(Date.now()-start)/1000))+'/s';
          $('upProgBar').style.width=pct+'%';
          $('sendSummary').textContent=T().uploadingFmt(idx+1,total,pct,spd);
          fileProg[idx]=pct;
          renderStaged();
          targets.forEach(function(tid){state.peerProg[tid]=pct;});
          Array.prototype.forEach.call($('peersStage').querySelectorAll('.peer-btn'),function(b){
            var tid=b.getAttribute('data-peer-id');
            var av=b.querySelector('.peer-avatar');
            if(av&&state.peerProg[tid]!=null)av.style.setProperty('--prog',state.peerProg[tid]);
          });
        }
      };
      xhr.onload=function(){var ok=xhr.status>=200&&xhr.status<300;fileProg[idx]=ok?'ok':'fail';renderStaged();resolve(ok);};
      xhr.onerror=function(){fileProg[idx]='fail';renderStaged();resolve(false);};
      xhr.send(file);
    });
  }
  $('upBtn').addEventListener('click',function(){
    if(!selectedFiles.length){toast(T().toastSelectFirst);return;}
    var targets=selectedTargetList();
    if(availableTargets().length&&!targets.length){toast(T().toastNeedTarget);return;}
    var btn=this;btn.disabled=true;state.uploading=true;
    $('upProgWrap').classList.add('show');
    var files=selectedFiles.slice(),ok=0,fail=0;
    files.reduce(function(p,f,i){
      return p.then(function(){return uploadOne(f,i,files.length,targets).then(function(r){if(r)ok++;else fail++;});});
    },Promise.resolve()).then(function(){
      toast(T().toastUploadDone(ok,fail));
      $('upProgWrap').classList.remove('show');$('upProgBar').style.width='0%';
      selectedFiles=[];fileProg={};state.peerProg={};state.uploading=false;btn.disabled=false;
      renderStaged();renderStage();poll();
    });
  });

  // Incoming Banner
  function renderIncoming(){
    var d=T(),list=state.incoming||[];
    $('incomingSec').classList.toggle('show',list.length>0);
    $('incomingCount').textContent=list.length;
    if(!list.length){$('incomingList').innerHTML='';return;}
    $('incomingList').innerHTML=list.map(function(t){
      var dl=location.origin+'/dl/'+encodeURIComponent(t.id);
      var prev=previewKind(t.file_name)?'<button class="btn ghost sm" data-inc-prev="'+esc(t.file_name)+'" data-url="'+esc(dl)+'">'+esc(d.preview)+'</button>':'';
      return '<div class="item"><div class="item-main"><div class="item-name">'+esc(t.file_name)+'</div>'
        +'<div class="item-meta">'+esc(d.incomingFrom)+' '+esc(t.sender_device||t.source||'')+' · '+fmtSize(t.size)+'</div></div>'
        +'<div class="acts">'+prev+'<a class="btn primary sm" href="'+esc(dl)+'">'+esc(d.download)+'</a>'
        +'<button class="btn blue sm" data-inc-done="'+esc(t.id)+'">'+esc(d.confirmRecv)+'</button></div></div>';
    }).join('');
  }
  $('incomingList').addEventListener('click',function(e){
    var p=e.target.closest('[data-inc-prev]');if(p){showPreview(p.getAttribute('data-inc-prev'),p.getAttribute('data-url'));return;}
    var b=e.target.closest('[data-inc-done]');if(!b)return;
    b.disabled=true;
    api('/api/mark/'+encodeURIComponent(b.getAttribute('data-inc-done')),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'delivered'})})
      .then(function(){toast(T().toastDone);return poll();})
      .catch(function(err){toast(T().toastFail+err.message);}).then(function(){b.disabled=false;});
  });

  // Transfers: Queue & Inbox
  function renderFiles(){
    var d=T(),all=state.files||[];
    var activeN=all.filter(function(t){return t.status==='pending'||t.status==='sending';}).length;
    $('navTransCount').textContent=all.length;
    $('queueNum').textContent=all.length;
    $('botTransBadge').textContent=activeN;
    $('botTransBadge').classList.toggle('show',activeN>0);
    var fs=all.filter(function(t){
      var st=t.status||'pending';
      if(state.filter==='pending'&&st!=='pending'&&st!=='sending')return false;
      if(state.filter==='delivered'&&st!=='delivered'&&st!=='done')return false;
      if(state.filter==='failed'&&st!=='failed')return false;
      if(state.query){
        var hay=((t.file_name||'')+' '+(t.target_device||'')+' '+(t.source||'')).toLowerCase();
        if(hay.indexOf(state.query.toLowerCase())<0)return false;
      }
      return true;
    });
    if(!fs.length){$('files').innerHTML='<div class="empty">'+esc(d.noFiles)+'</div>';return;}
    $('files').innerHTML=fs.map(function(t){
      var st=t.status||'pending',dl=location.origin+'/dl/'+encodeURIComponent(t.id);
      var ch=t.channel_used?'<span class="badge">'+esc(t.channel_used)+'</span>':'';
      var prev=previewKind(t.file_name)?'<button class="btn ghost sm" data-act="preview" data-name="'+esc(t.file_name)+'" data-url="'+esc(dl)+'">'+esc(d.preview)+'</button>':'';
      return '<div class="item"><div class="item-main"><div class="item-name">'+esc(t.file_name)
        +'<span class="badge st-'+esc(st)+'">'+esc(d.status[st]||st)+'</span>'+ch+'</div>'
        +'<div class="item-meta">'+fmtSize(t.size)+' · '+esc(d.target)+': '+esc(t.target_device)
        +' · '+fmtTime(t.created_at)+' · '+esc(d.downloads)+' '+(t.download_count||0)+'</div></div>'
        +'<div class="acts"><a class="btn primary sm" href="'+esc(dl)+'">'+esc(d.download)+'</a>'+prev
        +'<button class="btn ghost sm" data-act="qr" data-url="'+esc(dl)+'">'+esc(d.qr)+'</button>'
        +'<button class="btn blue sm" data-act="localsend" data-id="'+esc(t.id)+'">'+esc(d.pushLs)+'</button>'
        +'<button class="btn blue sm" data-act="taildrop" data-id="'+esc(t.id)+'">'+esc(d.pushTd)+'</button>'
        +'<button class="btn ghost sm" data-act="retry" data-id="'+esc(t.id)+'">'+esc(d.retry)+'</button>'
        +'<button class="btn danger sm" data-act="delete" data-id="'+esc(t.id)+'">'+esc(d.del)+'</button>'
        +'</div></div>';
    }).join('');
  }
  $('tabs').addEventListener('click',function(e){
    var b=e.target.closest('[data-filter]');if(!b)return;
    state.filter=b.getAttribute('data-filter');
    Array.prototype.forEach.call($('tabs').querySelectorAll('.chip'),function(x){x.classList.toggle('active',x===b);});
    renderFiles();
  });
  $('searchInput').addEventListener('input',function(){state.query=this.value.trim();renderFiles();});
  $('files').addEventListener('click',function(e){
    var b=e.target.closest('button[data-act]');if(!b)return;
    var act=b.getAttribute('data-act'),id=b.getAttribute('data-id');
    if(act==='qr'){showQr(b.getAttribute('data-url'));return;}
    if(act==='preview'){showPreview(b.getAttribute('data-name'),b.getAttribute('data-url'));return;}
    if(act==='delete'&&!confirm(T().confirmDelTask))return;
    var url=(act==='localsend'||act==='taildrop')?('/api/push/'+encodeURIComponent(id)):('/api/mark/'+encodeURIComponent(id));
    var body=(act==='localsend'||act==='taildrop')?{channel:act}:{action:act};
    b.disabled=true;toast(T().toastWorking);
    api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
      .then(function(){toast(T().toastDone);return poll();})
      .catch(function(err){toast(T().toastFail+err.message);}).then(function(){b.disabled=false;});
  });
  $('clearDoneBtn').addEventListener('click',function(){
    if(!confirm(T().confirmClearDone))return;
    api('/api/clear-done',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({delete_files:false})})
      .then(function(r){toast(T().toastCleared(r.cleared));return poll();})
      .catch(function(err){toast(T().toastFail+err.message);});
  });

  function renderInbox(){
    var d=T(),items=state.inbox||[];
    $('inboxNum').textContent=items.length;
    if(!items.length){$('inbox').innerHTML='<div class="empty">'+esc(d.noInbox)+'</div>';return;}
    $('inbox').innerHTML=items.map(function(f){
      var url='/inbox/'+encodeURIComponent(f.name);
      var prev=f.previewable?'<button class="btn ghost sm" data-inbox-prev="'+esc(f.name)+'" data-url="'+esc(url)+'">'+esc(d.preview)+'</button>':'';
      return '<div class="item"><div class="item-main"><div class="item-name">'+esc(f.name)+'</div>'
        +'<div class="item-meta">'+fmtSize(f.size)+' · '+fmtTime(f.mtime)+'</div></div>'
        +'<div class="acts">'+prev+'<a class="btn primary sm" href="'+esc(url)+'">'+esc(d.download)+'</a>'
        +'<button class="btn danger sm" data-inbox-del="'+esc(f.name)+'">'+esc(d.del)+'</button></div></div>';
    }).join('');
  }
  $('inbox').addEventListener('click',function(e){
    var p=e.target.closest('[data-inbox-prev]');if(p){showPreview(p.getAttribute('data-inbox-prev'),p.getAttribute('data-url'));return;}
    var d=e.target.closest('[data-inbox-del]');if(!d)return;
    if(!confirm(T().confirmDelInbox))return;
    api('/api/inbox/delete/'+encodeURIComponent(d.getAttribute('data-inbox-del')),{method:'POST'})
      .then(function(){toast(T().toastDone);return poll();})
      .catch(function(err){toast(T().toastFail+err.message);});
  });
  $('tdRecvBtn').addEventListener('click',function(){
    var btn=this;btn.disabled=true;toast(T().toastTdPull);
    api('/api/taildrop/receive',{method:'POST'}).then(function(r){
      var n=(r.files||[]).length;toast(n?T().toastTdGot(n):T().toastTdEmpty);return poll();
    }).catch(function(err){toast(T().toastFail+err.message);}).then(function(){btn.disabled=false;});
  });

  // Search
  var rsState={roots:[],items:[],total_matched:0,indexed_count:0,loaded:false},rsSeq=0,rsTimer=null,rsComposing=false;
  function renderSearch(){
    var d=T(),sel=$('rsRoot'),curVal=sel.value;
    sel.innerHTML='<option value="">'+esc(d.rsAllRoots)+'</option>'+rsState.roots.map(function(r){
      return '<option value="'+esc(r.id)+'">'+esc(r.name)+'</option>';
    }).join('');
    sel.value=curVal;
    if(!rsState.loaded){$('rsMeta').textContent='';$('rsList').innerHTML='<div class="empty">'+esc(d.rsEmpty)+'</div>';return;}
    $('rsMeta').textContent=d.rsMetaFmt(rsState.total_matched,rsState.indexed_count);
    if(!rsState.items.length){$('rsList').innerHTML='<div class="empty">'+esc(d.rsNoMatch)+'</div>';return;}
    $('rsList').innerHTML=rsState.items.map(function(f){
      var url='/api/search/dl?root='+encodeURIComponent(f.root_id)+'&path='+encodeURIComponent(f.rel_path);
      var prev=f.previewable?'<button class="btn ghost sm" data-rs-prev="'+esc(f.name)+'" data-url="'+esc(url)+'">'+esc(d.preview)+'</button>':'';
      return '<div class="item"><div class="item-main"><div class="item-name">'+esc(f.name)+'<span class="badge">'+esc(f.root_name)+'</span></div>'
        +'<div class="item-meta">'+esc(f.rel_path)+' · '+fmtSize(f.size)+' · '+fmtTime(f.mtime)+'</div></div>'
        +'<div class="acts">'+prev+'<a class="btn primary sm" href="'+esc(url)+'">'+esc(d.download)+'</a>'
        +'<button class="btn blue sm" data-rs-push="'+esc(f.root_id)+'" data-path="'+esc(f.rel_path)+'">'+esc(d.rsPush)+'</button></div></div>';
    }).join('');
  }
  function runSearch(){
    var seq=++rsSeq,q=$('rsQuery').value.trim(),root=$('rsRoot').value,sort=$('rsSort').value;
    api('/api/search?q='+encodeURIComponent(q)+'&root='+encodeURIComponent(root)+'&sort='+encodeURIComponent(sort)+'&limit=50')
      .then(function(r){
        if(seq!==rsSeq)return;
        rsState.roots=r.roots||[];rsState.items=r.items||[];
        rsState.total_matched=r.total_matched||0;rsState.indexed_count=r.indexed_count||0;
        rsState.loaded=true;renderSearch();
      }).catch(function(err){if(seq===rsSeq)toast(T().toastFail+err.message);});
  }
  function scheduleSearch(){clearTimeout(rsTimer);rsTimer=setTimeout(runSearch,300);}
  $('rsBtn').addEventListener('click',runSearch);
  $('rsRoot').addEventListener('change',runSearch);
  $('rsSort').addEventListener('change',runSearch);
  $('rsQuery').addEventListener('compositionstart',function(){rsComposing=true;});
  $('rsQuery').addEventListener('compositionend',function(){rsComposing=false;scheduleSearch();});
  $('rsQuery').addEventListener('input',function(){if(!rsComposing)scheduleSearch();});
  $('rsQuery').addEventListener('keydown',function(e){if(e.key==='Enter')runSearch();});
  $('rsChips').addEventListener('click',function(e){
    var b=e.target.closest('[data-rs-chip]');if(!b)return;
    $('rsQuery').value=b.getAttribute('data-rs-chip');runSearch();
  });
  $('rsReindexBtn').addEventListener('click',function(){
    var btn=this;btn.disabled=true;
    api('/api/search/reindex',{method:'POST'}).then(function(r){toast(T().rsReindexed(r.indexed_count||0));runSearch();})
      .catch(function(err){toast(T().toastFail+err.message);}).then(function(){btn.disabled=false;});
  });
  $('rsList').addEventListener('click',function(e){
    var p=e.target.closest('[data-rs-prev]');if(p){showPreview(p.getAttribute('data-rs-prev'),p.getAttribute('data-url'));return;}
    var b=e.target.closest('[data-rs-push]');if(!b)return;
    b.disabled=true;
    api('/api/search/enqueue',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({root_id:b.getAttribute('data-rs-push'),rel_path:b.getAttribute('data-path'),push:true})})
      .then(function(){toast(T().rsQueued);return poll();})
      .catch(function(err){toast(T().toastFail+err.message);}).then(function(){b.disabled=false;});
  });

  // Clipboard
  function renderNotes(){
    var d=T(),ns=state.notes||[];
    $('noteCount').textContent=ns.length;
    if(!ns.length){$('notes').innerHTML='<div class="empty">'+esc(d.noNotes)+'</div>';return;}
    $('notes').innerHTML=ns.map(function(n){
      return '<div class="item"><div class="item-main"><p class="note-body">'+esc(n.content)+'</p>'
        +'<div class="item-meta">'+esc(n.source||'web')+' · '+fmtTime(n.created_at)+'</div></div>'
        +'<div class="acts"><button class="btn primary sm" data-note-copy="'+esc(n.id)+'">'+esc(d.copy)+'</button>'
        +'<button class="btn danger sm" data-note-del="'+esc(n.id)+'">'+esc(d.del)+'</button></div></div>';
    }).join('');
  }
  function submitNote(push){
    var content=$('noteInput').value.trim();if(!content){toast(T().toastEnterNote);return;}
    var payload={content:content,source:'web'};if(push)payload.push_device='all';
    api('/api/notes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})
      .then(function(){$('noteInput').value='';toast(push?T().toastSavedPush:T().toastSavedNote);return poll();})
      .catch(function(err){toast(T().toastFail+err.message);});
  }
  $('noteSaveBtn').addEventListener('click',function(){submitNote(false);});
  $('notePushBtn').addEventListener('click',function(){submitNote(true);});
  $('notes').addEventListener('click',function(e){
    var c=e.target.closest('[data-note-copy]');
    if(c){var it=(state.notes||[]).find(function(x){return x.id===c.getAttribute('data-note-copy');});if(it)copyText(it.content).then(function(){toast(T().toastCopied);});return;}
    var d=e.target.closest('[data-note-del]');
    if(d){api('/api/notes/delete/'+encodeURIComponent(d.getAttribute('data-note-del')),{method:'POST'}).then(function(){toast(T().toastDone);return poll();}).catch(function(err){toast(T().toastFail+err.message);});}
  });

  function renderAll(){renderStage();renderIncoming();renderFiles();renderInbox();renderNotes();renderSearch();}
  function poll(){
    return Promise.all([api('/api/status'),api('/api/incoming'),api('/api/files'),api('/api/notes'),api('/api/inbox')])
      .then(function(r){
        state.status=r[0];state.incoming=r[1]||[];state.files=r[2]||[];state.notes=r[3]||[];state.inbox=r[4]||[];
        renderAll();
      }).catch(function(err){console.warn(err);});
  }
  applyLang();
  poll();
  setInterval(poll,3000);
})();
</script>
</body>
</html>
"""
