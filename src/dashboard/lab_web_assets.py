"""Styles and interaction logic shared by both web releases."""

import lab_storage_view as storage_view

HOST_METRICS_CSS = """
:root,[data-theme="dark"]{--bar-reserve:rgba(255,255,255,0.17);--bar-tick:rgba(244,244,245,0.65)}
[data-theme="light"]{--bar-reserve:rgba(15,23,42,0.14);--bar-tick:#64748b}
.host-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:var(--bg-subtle);border-bottom:1px solid var(--border-subtle)}
.host-metrics.cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}
.host-stat.cpu-stat{container-type:inline-size}
@container (max-width:245px){
 .cpu-stat .host-top{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:3px 6px}
 .cpu-stat .host-lhs{display:contents}
 .cpu-stat .host-rhs{grid-column:2;grid-row:1}
 .cpu-stat .host-detail{grid-row:2;grid-column:1/-1;white-space:normal;overflow-wrap:anywhere}
}
.cpu-stat .host-detail{color:var(--text-secondary)}
.cpu-stat .host-top .host-sub{display:inline}
.host-stat{padding:9px 16px 10px;min-width:0;display:flex;flex-direction:column;justify-content:center;gap:5px}
.host-stat+.host-stat{border-left:1px solid var(--border-subtle)}
.host-top{display:flex;align-items:baseline;justify-content:space-between;gap:8px;min-width:0;line-height:1.35}
.host-lhs{display:inline-flex;align-items:baseline;gap:7px;min-width:0;overflow:hidden}
.host-rhs{display:inline-flex;align-items:baseline;gap:4px;flex-shrink:0;white-space:nowrap}
.host-lbl{font-size:12px;font-weight:600;color:var(--text-primary);letter-spacing:0.01em;flex-shrink:0;white-space:nowrap}
.host-detail{font-size:11.5px;color:var(--text-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.host-sub{font-size:11px;font-weight:400;color:var(--text-muted);white-space:nowrap}
.host-pct{font-size:12px;font-weight:600;color:var(--text-primary);flex-shrink:0;white-space:nowrap}
.host-pct.ok{color:var(--ok-fg)}
.host-pct.unknown{color:var(--text-muted)}
.host-pct.warn{color:var(--warn-fg)}
.host-pct.err{color:var(--err-fg)}
.host-track,.dual-track{height:4px;position:relative;background:var(--bar-track);border-radius:999px;overflow:hidden}
.host-track>.meter-fill{height:100%;border-radius:999px;transition:width .25s ease}
.dual-track i{position:absolute;inset:0 auto 0 0;border-radius:999px;transition:width .25s ease}
.dual-track .reserve{background:var(--bar-reserve)}
.dual-track .used{background:var(--actual-color)}
.dual-track .tick{width:1.5px;background:var(--bar-tick);box-shadow:0 0 0 1px var(--bg-surface);border-radius:0;transform:translateX(-0.75px)}
.dual-meter{--actual-color:var(--info-dot)}
.dual-meter.warn{--actual-color:var(--warn-dot)}
.dual-meter.err{--actual-color:var(--err-dot)}
td.dual-meter{min-width:205px}
td.dual-meter .dual-track{margin-top:5px}
.meter-track{height:4px!important;border-radius:999px!important;margin-top:5px!important}
.meter-fill{border-radius:999px!important}
table.data-table thead th:first-child,table.data-table tbody td:first-child{padding-left:16px}
table.data-table thead th:last-child,table.data-table tbody td:last-child{padding-right:16px}
@media(max-width:1200px){.host-metrics .host-sub{display:none}}
@media(max-width:1040px){.host-metrics:not(.cols-3){grid-template-columns:repeat(2,minmax(0,1fr))}.host-metrics:not(.cols-3) .host-stat:nth-child(3){border-left:none}.host-metrics:not(.cols-3) .host-stat:nth-child(n+3){border-top:1px solid var(--border-subtle)}.host-metrics .host-sub{display:inline}}
@media(max-width:760px){.host-metrics.cols-3{grid-template-columns:1fr}.host-metrics.cols-3 .host-stat+.host-stat{border-left:none;border-top:1px solid var(--border-subtle)}}
@media(max-width:600px){.host-metrics{grid-template-columns:1fr!important}.host-metrics .host-stat+.host-stat{border-left:none!important;border-top:1px solid var(--border-subtle)}.host-stat{padding:8px 14px 9px}}
""".strip()

COMMON_CSS = (
    """
:root,[data-theme="dark"]{
  --bg-canvas:#09090b;--bg-header:rgba(9,9,11,0.88);--bg-surface:#111113;--bg-subtle:#17171b;
  --bg-hover:#1e1e24;--bg-code:#0c0c0f;--border-subtle:rgba(255,255,255,0.07);
  --border-default:rgba(255,255,255,0.11);--border-strong:rgba(255,255,255,0.18);
  --text-primary:#f4f4f5;--text-secondary:#a1a1aa;--text-muted:#71717a;
  --accent:#3b82f6;--accent-hover:#2563eb;--accent-soft:rgba(59,130,246,0.12);--accent-border:rgba(59,130,246,0.28);
  --ok-fg:#34d399;--ok-dot:#10b981;--ok-bg:rgba(16,185,129,0.10);--ok-border:rgba(16,185,129,0.24);
  --info-fg:#60a5fa;--info-dot:#3b82f6;--info-bg:rgba(59,130,246,0.10);--info-border:rgba(59,130,246,0.24);
  --warn-fg:#fbbf24;--warn-dot:#f59e0b;--warn-bg:rgba(245,158,11,0.10);--warn-border:rgba(245,158,11,0.24);
  --err-fg:#f87171;--err-dot:#ef4444;--err-bg:rgba(239,68,68,0.10);--err-border:rgba(239,68,68,0.24);
  --violet-fg:#a5b4fc;--violet-dot:#6366f1;--violet-bg:rgba(99,102,241,0.12);--violet-border:rgba(99,102,241,0.26);
  --neutral-fg:#a1a1aa;--neutral-dot:#71717a;--neutral-bg:rgba(113,113,122,0.12);--neutral-border:rgba(113,113,122,0.24);
  --bar-track:#1f1f25;--bar-other:#52525b;--shadow-card:inset 0 1px 0 rgba(255,255,255,0.03)
}
[data-theme="light"]{
  --bg-canvas:#f6f7f9;--bg-header:rgba(255,255,255,0.92);--bg-surface:#ffffff;--bg-subtle:#f3f4f6;
  --bg-hover:#ebedf0;--bg-code:#f4f5f7;--border-subtle:#e5e7eb;--border-default:#d1d5db;--border-strong:#9ca3af;
  --text-primary:#111827;--text-secondary:#4b5563;--text-muted:#6b7280;
  --accent:#2563eb;--accent-hover:#1d4ed8;--accent-soft:rgba(37,99,235,0.08);--accent-border:rgba(37,99,235,0.24);
  --ok-fg:#047857;--ok-dot:#10b981;--ok-bg:#ecfdf5;--ok-border:#a7f3d0;
  --info-fg:#1d4ed8;--info-dot:#2563eb;--info-bg:#eff6ff;--info-border:#bfdbfe;
  --warn-fg:#b45309;--warn-dot:#d97706;--warn-bg:#fffbeb;--warn-border:#fde68a;
  --err-fg:#b91c1c;--err-dot:#dc2626;--err-bg:#fef2f2;--err-border:#fecaca;
  --violet-fg:#4338ca;--violet-dot:#4f46e5;--violet-bg:#eef2ff;--violet-border:#c7d2fe;
  --neutral-fg:#4b5563;--neutral-dot:#6b7280;--neutral-bg:#f3f4f6;--neutral-border:#d1d5db;
  --bar-track:#e5e7eb;--bar-other:#9ca3af;--shadow-card:0 1px 2px rgba(15,23,42,0.04)
}
*{box-sizing:border-box}
button,input,select,textarea{font-family:inherit}
html,body{margin:0;padding:0}
:root{--ui-font:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif}
body{font-family:var(--ui-font);background:var(--bg-canvas);color:var(--text-primary);font-size:13px;line-height:1.55;-webkit-font-smoothing:antialiased}
a{color:var(--info-fg)}
.mono,code,pre{font-family:"JetBrains Mono","SFMono-Regular",ui-monospace,Menlo,Monaco,Consolas,monospace}
.num{font-variant-numeric:tabular-nums}
.wrap{min-height:100vh}
.app-header{position:sticky;top:0;z-index:40;background:var(--bg-header);backdrop-filter:blur(10px);border-bottom:1px solid var(--border-subtle)}
.app-header-inner{max-width:1360px;margin:0 auto;padding:0 24px;height:50px;display:flex;align-items:center;gap:14px}
.brand{display:inline-flex;align-items:center;gap:9px;text-decoration:none;color:var(--text-primary);flex-shrink:0}
.brand-mark{width:24px;height:24px;border-radius:6px;background:var(--bg-subtle);border:1px solid var(--border-default);display:inline-flex;align-items:center;justify-content:center;color:var(--text-primary)}
.lab-version{font-size:10px;line-height:16px;background:var(--bg-subtle);border:1px solid var(--border-default);border-radius:5px;padding:0 5px;color:var(--text-secondary);white-space:nowrap}@media(max-width:420px){.brand .brand-mark{display:none}.brand .lab-version{padding:0 3px}}
.brand-name{font-size:14px;font-weight:600;letter-spacing:-0.02em}
.brand-sep{width:1px;height:16px;background:var(--border-default);margin:0 2px}
.cluster-live{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;color:var(--text-muted);white-space:nowrap}
.app-nav{display:flex;align-items:stretch;height:50px;gap:2px;margin-left:4px;overflow-x:auto;scrollbar-width:none}
.app-nav::-webkit-scrollbar{display:none}
.nav-tab{position:relative;display:inline-flex;align-items:center;padding:0 11px;border:none;background:transparent;color:var(--text-secondary);font-size:13px;font-weight:500;cursor:pointer;white-space:nowrap;transition:color .15s ease;text-decoration:none}
.nav-tab:hover{color:var(--text-primary)}
.nav-tab.active{color:var(--text-primary);font-weight:600}
.nav-tab.active::after{content:"";position:absolute;left:9px;right:9px;bottom:0;height:2px;background:var(--accent);border-radius:2px 2px 0 0}
.header-right{margin-left:auto;display:inline-flex;align-items:center;gap:8px;flex-shrink:0}
.icon-btn{display:inline-flex;align-items:center;justify-content:center;gap:5px;height:30px;padding:0 9px;border-radius:6px;border:1px solid var(--border-default);background:var(--bg-surface);color:var(--text-secondary);font-family:inherit;font-size:12px;font-weight:500;line-height:1;cursor:pointer;transition:border-color .15s ease,color .15s ease,background .15s ease;white-space:nowrap;text-decoration:none}
.icon-btn:hover{color:var(--text-primary);border-color:var(--border-strong);background:var(--bg-hover)}
.icon-btn.icon-only{padding:0;aspect-ratio:1}
.user-chip{display:inline-flex;align-items:center;height:30px;border-radius:6px;border:1px solid var(--border-default);background:var(--bg-surface);overflow:hidden;font-size:12px;line-height:1}
.user-chip.active{border-color:var(--accent)}
.user-chip-id{display:inline-flex;align-items:center;gap:6px;padding:0 10px;color:var(--text-primary);font-size:12.5px;font-weight:500;line-height:1;text-decoration:none;height:100%}
.user-chip-id:hover{background:var(--bg-hover)}
.role-tag{display:inline-flex;align-items:center;height:18px;font-size:10px;font-weight:600;line-height:1;letter-spacing:0.04em;padding:0 5px;border-radius:3px;background:var(--info-bg);color:var(--info-fg);border:1px solid var(--info-border)}
.nav-logout-form{margin:0;display:inline-flex;height:100%}
.user-chip-out{display:inline-flex;align-items:center;justify-content:center;height:100%;border:none;border-left:1px solid var(--border-subtle);background:transparent;color:var(--text-muted);padding:0 10px;font-family:inherit;font-size:12px;font-weight:500;line-height:1;cursor:pointer;transition:background .15s ease,color .15s ease;white-space:nowrap}
.user-chip-out:hover{background:var(--err-bg);color:var(--err-fg)}
.profile-edit,.profile-action{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0}
.profile-edit input{width:154px;max-width:100%}
.profile-link{border-bottom:1px solid var(--border-subtle)}
.profile-link summary{cursor:pointer;list-style:none;border:0}
.profile-link summary::-webkit-details-marker{display:none}
.profile-link summary>span:first-child,.set-row>div:first-child{flex:1 1 340px;min-width:0}
.profile-link .set-desc{display:block;line-height:1.6}
.profile-link:not([open]) .btn span+span,.profile-link[open] .btn span:first-child{display:none}
.profile-form{margin:0;padding:0 16px 16px}
.profile-form>.set-desc{margin:0 0 12px;color:var(--text-primary)}
.profile-fields{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.profile-fields label{display:grid;gap:5px;min-width:0}
.profile-fields .uinput{width:100%;min-width:0}
.profile-action{justify-content:space-between;margin-top:14px;font-size:13px}
.profile-action input{accent-color:var(--accent);vertical-align:middle}
@media(max-width:560px){.profile-fields{grid-template-columns:1fr}.profile-edit{width:100%}.profile-edit input{flex:1;min-width:0}}
.set-list{display:flex;flex-direction:column}
.set-row{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:14px 16px;border-bottom:1px solid var(--border-subtle);flex-wrap:wrap}
.set-row:last-child{border-bottom:none}
.set-title{font-size:13.5px;font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:8px}
.set-desc{font-size:12.5px;color:var(--text-secondary);margin-top:3px}
.main-wrap,.lab-alerts{max-width:1360px;margin:0 auto;padding:22px 24px 48px}
.wrap>.lab-alerts{padding-block:0}
.lab-alerts{display:flow-root;overflow-wrap:anywhere}
.lab-alerts :is(#lab-cluster-alerts,#lab-page-alerts)>:is(.notice,.alert-err,.alert-ok){margin:12px 0 0;flex-wrap:wrap}
#lab-page-alerts .notice>*{min-width:0;max-width:100%}
.page-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:16px}
.page-title{margin:0;font-size:19px;font-weight:600;letter-spacing:-0.015em;color:var(--text-primary)}
.page-sub{margin:3px 0 0;font-size:12.5px;color:var(--text-muted)}
.link-login{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;gap:10px;align-items:center}
.link-login input.uinput{width:100%;min-width:0;max-width:100%}
.unlink summary{cursor:pointer;color:var(--text-secondary);margin-top:8px}
.unlink form{margin-top:10px;flex-wrap:wrap}
@media(max-width:640px){.link-login{grid-template-columns:minmax(0,1fr)}.link-login .uinput,.link-login button{min-height:40px}}
.toolbar{display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
.toolbar:has(> #jobs-filter-extra){flex-flow:column-reverse nowrap;align-items:flex-end;gap:6px;max-width:100%}
#jobs-filter-extra{max-width:100%;overflow-wrap:anywhere;text-align:right}
.seg-ctrl{display:inline-flex;background:var(--bg-subtle);border:1px solid var(--border-default);border-radius:6px;padding:2px}
.seg-ctrl{margin:0}.seg-btn{font-family:inherit;border:none;background:transparent;color:var(--text-secondary);padding:4px 11px;border-radius:4px;font-size:12.5px;font-weight:500;cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;gap:5px;transition:background .15s ease,color .15s ease;white-space:nowrap}
.seg-btn:hover{color:var(--text-primary)}
.seg-btn.active{background:var(--bg-surface);color:var(--text-primary);box-shadow:0 1px 2px rgba(0,0,0,0.22)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;height:31px;padding:0 12px;border-radius:6px;font-size:12.5px;font-weight:500;cursor:pointer;text-decoration:none;border:1px solid transparent;background:var(--accent);color:#fff;transition:background .15s ease,border-color .15s ease,color .15s ease;white-space:nowrap;user-select:none}
.btn:hover{background:var(--accent-hover)}
.btn[disabled]{opacity:0.55;cursor:not-allowed}
.btn-primary{background:var(--accent);color:#fff}
.btn-primary:hover{background:var(--accent-hover)}
.btn-secondary,.btn.ghost{background:var(--bg-surface);color:var(--text-primary);border-color:var(--border-default)}
.btn-secondary:hover,.btn.ghost:hover{background:var(--bg-hover);border-color:var(--border-strong)}
.btn-danger,.btn.danger{background:var(--err-bg);color:var(--err-fg);border-color:var(--err-border)}
.btn-danger:hover,.btn.danger:hover{background:rgba(239,68,68,0.18)}
.notice,.drain-banner,.callout,.alert-ok,.alert-err{background:var(--bg-surface);border:1px solid var(--border-default);border-left:3px solid var(--warn-dot);border-radius:8px;padding:12px 15px;margin-bottom:14px;font-size:12.5px;color:var(--text-secondary);box-shadow:var(--shadow-card);line-height:1.55}
.notice.info,.callout{border-left-color:var(--accent)}
.notice.ok,.alert-ok{border-left-color:var(--ok-dot);color:var(--text-primary)}
.notice.err,.alert-err{border-left-color:var(--err-dot);color:var(--err-fg)}
.notice-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:4px}
.notice-title{font-size:13px;font-weight:600;color:var(--text-primary);display:inline-flex;align-items:center;gap:8px;flex-wrap:wrap}
.notice-body{font-size:12.5px;color:var(--text-secondary);line-height:1.55}
.kpi-ledger{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));background:var(--bg-surface);border:1px solid var(--border-default);border-radius:8px;margin-bottom:16px;overflow:hidden;box-shadow:var(--shadow-card)}
.kpi-cell{padding:14px 16px;border-right:1px solid var(--border-subtle)}
.kpi-cell:last-child{border-right:none}
.kpi-label{font-size:11.5px;font-weight:500;color:var(--text-muted);display:flex;align-items:center;gap:6px;letter-spacing:0.01em}
.kpi-val{font-size:22px;font-weight:600;letter-spacing:-0.02em;color:var(--text-primary);margin-top:4px;line-height:1.25;font-variant-numeric:tabular-nums}
.kpi-foot{font-size:11.5px;color:var(--text-muted);margin-top:4px}
.panel,.card{background:var(--bg-surface);border:1px solid var(--border-default);border-radius:8px;margin-bottom:14px;overflow:hidden;box-shadow:var(--shadow-card)}
.card{padding:16px}
.panel.draining,.card.draining{border-color:var(--warn-border)}
.panel-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;padding:10px 16px;border-bottom:1px solid var(--border-subtle);background:var(--bg-subtle)}
.panel-title-group{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
.panel-title,.card h2,.card h3{margin:0;font-size:13.5px;font-weight:600;color:var(--text-primary)}
.card h2,.card h3{margin-bottom:10px}
.panel-meta,.card h3 small{font-size:12px;color:var(--text-muted);font-weight:400}
.panel-body{padding:14px 16px}
.sec-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin:20px 0 10px}
.sec-head h2{margin:0;font-size:14px;font-weight:600;color:var(--text-primary);letter-spacing:-0.01em}
.sec-note{font-size:12px;color:var(--text-muted)}
.dot{width:6px;height:6px;border-radius:50%;display:inline-block;flex-shrink:0}
.dot.ok{background:var(--ok-dot)} .dot.info{background:var(--info-dot)} .dot.warn{background:var(--warn-dot)}
.dot.err{background:var(--err-dot)} .dot.violet{background:var(--violet-dot)} .dot.neutral{background:var(--neutral-dot)}
.chip,.b{display:inline-flex;align-items:center;gap:5px;padding:2px 7px;border-radius:4px;font-size:11.5px;font-weight:500;border:1px solid transparent;white-space:nowrap;line-height:1.4}
.chip.ok,.b.free,.b.mps{background:var(--ok-bg);color:var(--ok-fg);border-color:var(--ok-border)}
.chip.info,.b.slurm{background:var(--info-bg);color:var(--info-fg);border-color:var(--info-border)}
.chip.warn,.b.legacy,.b.cg{background:var(--warn-bg);color:var(--warn-fg);border-color:var(--warn-border)}
.chip.err,.b.warn{background:var(--err-bg);color:var(--err-fg);border-color:var(--err-border)}
.chip.violet,.b.excl{background:var(--violet-bg);color:var(--violet-fg);border-color:var(--violet-border)}
.chip.neutral,.b.full{background:var(--neutral-bg);color:var(--neutral-fg);border-color:var(--neutral-border)}
.tag-mono,.media-tag{font-family:"JetBrains Mono",ui-monospace,monospace;font-size:11px;padding:1px 5px;border-radius:4px;background:var(--bg-subtle);border:1px solid var(--border-subtle);color:var(--text-secondary);white-space:nowrap}
.table-wrap{overflow-x:auto}
table.data-table,table{width:100%;border-collapse:collapse;font-size:12.5px}
table.data-table thead th,th{text-align:left;padding:8px 14px;font-size:11.5px;font-weight:500;color:var(--text-muted);border-bottom:1px solid var(--border-subtle);white-space:nowrap;letter-spacing:0.02em}
table.data-table tbody td,td{padding:9px 14px;border-bottom:1px solid var(--border-subtle);vertical-align:middle;color:var(--text-primary)}
table.data-table tbody tr.job-paused td{background:var(--warn-bg)}
table.data-table tbody tr:last-child td,tr:last-child td{border-bottom:none}
table.data-table tbody tr:hover{background:var(--bg-hover)}
.td-sub,.subline{display:block;font-size:11.5px;color:var(--text-muted);margin-top:2px;line-height:1.35}
.text-right{text-align:right!important}
"""
    + "\n"
    + HOST_METRICS_CSS
    + "\n"
    + """
.meter-cell{min-width:128px}
.meter-top{display:flex;justify-content:space-between;align-items:baseline;gap:8px;font-size:12px;font-variant-numeric:tabular-nums}
.meter-track{height:4px;background:var(--bar-track);border-radius:999px;overflow:hidden;margin-top:5px}
.meter-fill{height:100%;border-radius:999px}
.meter-fill.ok{background:var(--ok-dot)} .meter-fill.info{background:var(--info-dot)}
.meter-fill.warn{background:var(--warn-dot)} .meter-fill.err{background:var(--err-dot)}
code{background:var(--bg-code);border:1px solid var(--border-subtle);padding:1px 5px;border-radius:4px;font-size:12px;color:var(--text-primary);font-variant-numeric:tabular-nums}
pre{background:var(--bg-code);border:1px solid var(--border-subtle);border-radius:6px;padding:12px 14px;overflow-x:auto;font-size:12px;line-height:1.6;color:var(--text-secondary);margin:8px 0}
.grid-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-bottom:14px}
.grid-2>.panel,.grid-2>.card{margin-bottom:0}
.cap-item{padding:10px 12px;background:var(--bg-subtle);border:1px solid var(--border-subtle);border-radius:6px}
.cap-item+.cap-item{margin-top:8px}
.cap-row-top{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:8px;margin-bottom:6px;font-size:12.5px}
.cap-avail{font-size:14px;font-weight:600;font-variant-numeric:tabular-nums}
.cap-track{height:6px;background:var(--bar-track);border-radius:2px;overflow:hidden;display:flex;align-items:stretch}
.cap-seg-me{background:var(--violet-dot);flex-shrink:0}
.cap-seg-other-ok{background:var(--ok-dot)}
.meter-fill.unknown,.cap-seg-other-unknown{background:var(--bar-other)}
.cap-seg-other-warn{background:var(--warn-dot)}
.cap-seg-other-err{background:var(--err-dot)}
.cap-meta{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-top:6px;font-size:11.5px;color:var(--text-muted);font-variant-numeric:tabular-nums}
.pool-pills{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.pool-pill{background:var(--bg-subtle);border:1px solid var(--border-subtle);border-radius:5px;padding:4px 9px;font-size:11.5px;color:var(--text-secondary);display:inline-flex;align-items:center;gap:6px;font-variant-numeric:tabular-nums}
.pool-tag{font-size:10.5px;padding:1px 5px;border-radius:4px;background:var(--info-bg);color:var(--info-fg);border:1px solid var(--info-border);margin-left:5px;font-weight:500}
.dir-box{background:var(--bg-subtle);border:1px solid var(--border-subtle);border-radius:6px;padding:10px 12px}
.dir-box+.dir-box{margin-top:10px}
.dir-box-head{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px;font-size:12.5px}
table.dir-table{width:100%;border-collapse:collapse;font-size:12px}
table.dir-table td{padding:5px 4px;border-bottom:1px solid var(--border-subtle);vertical-align:middle}
table.dir-table tr:last-child td{border-bottom:none}
.dir-name{max-width:250px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:inline-block;vertical-align:bottom}
.dir-bar{height:3px;background:var(--bar-track);border-radius:2px;margin-top:3px;max-width:150px;overflow:hidden}
.dir-bar-fill{height:100%;background:var(--accent)}
details.dir-more{margin-top:6px}
details.dir-more summary{cursor:pointer;color:var(--info-fg);font-size:11.5px;user-select:none;padding:2px 0}
.rule-box{background:var(--bg-subtle);border:1px solid var(--border-subtle);border-radius:6px;padding:12px 14px}
.rule-box h4{margin:0 0 8px;font-size:13px;font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:7px}
.rule-box ul{margin:0;padding-left:16px;color:var(--text-secondary);font-size:12.5px;line-height:1.65}
.legend{display:inline-flex;align-items:center;gap:14px;flex-wrap:wrap;font-size:11.5px;color:var(--text-muted)}
.legend-item{display:inline-flex;align-items:center;gap:5px}
.legend-sw{width:8px;height:8px;border-radius:2px;display:inline-block}
.userbar{display:flex;flex-wrap:wrap;align-items:center;gap:10px;background:var(--bg-subtle);border:1px solid var(--border-subtle);border-radius:6px;padding:10px 12px;margin-bottom:10px;font-size:12.5px}
input.uinput,select.uinput,textarea.uinput{background:var(--bg-canvas);color:var(--text-primary);border:1px solid var(--border-default);border-radius:6px;padding:6px 10px;font-size:12.5px;outline:none;min-height:32px}
input.uinput:focus,select.uinput:focus,textarea.uinput:focus{border-color:var(--accent)}
.form-grid{display:grid;grid-template-columns:160px minmax(0,1fr);gap:10px 14px;align-items:center;max-width:740px}
.form-grid>*,.form-row>*{min-width:0;max-width:100%}
.form-grid>.uinput{width:100%;max-width:420px;line-height:1.45}
.form-grid label,.reg-caption{color:var(--text-secondary);font-size:12.5px;font-weight:500}
.registration .form-grid>.uinput{max-width:520px}
.form-grid textarea{resize:vertical;overflow-wrap:anywhere}
.reg-caption{align-self:start;padding-top:5px}
.reg-nodes{display:grid;grid-template-columns:minmax(0,1fr);gap:7px;max-width:520px}
.form-grid .reg-node,.form-grid .reg-permission{display:flex;gap:10px;cursor:pointer;align-items:center;font-weight:400;min-width:0}
.form-grid .reg-node{padding:8px 11px;border-radius:8px;border:1px solid var(--border-default);background:var(--bg-subtle);color:var(--text-primary)}
.reg-node:focus-within{outline:2px solid var(--accent);outline-offset:1px}
.reg-node:has(:checked){background:var(--accent-soft);border-color:var(--accent-border)}
.reg-node-info{min-width:0;flex:1;display:grid;gap:2px;overflow-wrap:anywhere}
.reg-node-info strong{font-size:13px;font-weight:600}
.reg-node-meta{display:flex;flex-wrap:wrap;justify-content:space-between;column-gap:8px;color:var(--text-secondary);font-size:12px}
.reg-node-meta .num{white-space:nowrap}
.reg-actions{display:flex;flex-wrap:wrap;gap:8px;margin-top:8px}
.form-grid input[type=checkbox]{flex:none;width:16px;height:16px;accent-color:var(--accent);margin:0}
.form-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.mailwrap{max-width:780px}
.mail-hint{color:var(--text-secondary);font-size:12.5px;margin:0 0 12px;line-height:1.55}
.choices{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:12px 0 14px}
.choices label.choice-item{display:flex;align-items:flex-start;gap:10px;cursor:pointer;padding:10px 12px;border:1px solid var(--border-default);border-radius:6px;background:var(--bg-subtle);transition:border-color .15s ease,background .15s ease}
.choices label.choice-item:hover{border-color:var(--border-strong)}
.choices label.choice-item:has(input:checked){background:var(--accent-soft);border-color:var(--accent-border)}
.choices input[type="checkbox"]{accent-color:var(--accent);width:15px;height:15px;margin-top:2px;flex-shrink:0}
.choice-text{display:flex;flex-direction:column;gap:2px;min-width:0}
.choice-title{font-size:13px;font-weight:500;color:var(--text-primary);line-height:1.35}
.choice-desc{font-size:11.5px;color:var(--text-muted);line-height:1.4}
.drain-note{background:var(--warn-bg);border-bottom:1px solid var(--warn-border);color:var(--text-secondary);padding:9px 16px;font-size:12px;line-height:1.5}
@media(max-width:960px){.grid-2,.choices{grid-template-columns:1fr}.app-header-inner{padding:0 14px}.main-wrap,.lab-alerts{padding:16px 14px 36px}.cluster-live,.brand-sep{display:none}}
@media(max-width:650px){.kpi-cell{border-right:none;border-bottom:1px solid var(--border-subtle)}}
"""
)
COMMON_CSS += r"""
@media(max-width:960px){
  .app-header-inner{display:grid;grid-template-columns:auto minmax(0,1fr);grid-template-rows:auto auto;height:auto;padding:0 12px;gap:0 8px}
  .header-right{grid-column:2;grid-row:1;min-width:0;max-width:100%;padding:8px 0;gap:6px}
  .header-right .icon-btn,.header-right .role-tag,.header-right .dot,.header-right .nav-logout-form{flex-shrink:0}
  .user-chip,.user-chip-id{min-width:0}
  .user-chip-id{gap:4px;padding:0 7px}
  .user-chip-id>.mono:not(.role-tag){white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .user-chip-out{white-space:nowrap;padding:0 8px}
  .app-nav{grid-column:1/-1;grid-row:2;display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:0;height:auto;margin:0 -6px;overflow:visible}
  .nav-tab{justify-content:center;min-height:38px;padding:0;white-space:normal;text-align:center;font-size:clamp(12px,3.5vw,14px)}
}
@media(max-width:360px){
  .app-header-inner{padding:0 9px}
  .brand{gap:5px}
  .header-right .icon-btn{width:32px;padding:0}
  .header-right #theme-lbl{display:none}
}
/* Use the same field metrics in dialogs, account forms and landscape touch views. */
#lab-guest{overflow-wrap:anywhere}
@media(max-width:1024px),(pointer:coarse){
  html{-webkit-text-size-adjust:100%;text-size-adjust:100%;--form-text:13.5px}
  .main-wrap .uinput,html #lab-guest .uinput{max-width:100%;min-width:0;font-size:16px;min-height:42px;line-height:1.4}
  .uinput::placeholder{font-family:var(--ui-font);font-size:var(--form-text);color:var(--text-secondary);font-weight:400;opacity:1}
}
.lab-search{display:contents}
.mobile-tools{display:none}
@media(max-width:760px){
  html{scroll-padding-top:98px}
  .main-wrap,.lab-alerts{padding:14px 12px calc(32px + env(safe-area-inset-bottom));overflow-wrap:anywhere}
  .page-head{gap:10px;margin-bottom:12px}
  .page-title{font-size:18px}
  .toolbar,.panel-title-group,.set-row>*{min-width:0;max-width:100%}
  .toolbar:has(.seg-ctrl),.seg-ctrl{width:100%}
  #jobs-filter-extra{width:100%;text-align:center}
  .seg-btn{flex:1 1 auto;text-align:center;white-space:normal;padding:8px 5px;min-height:34px}
  .panel,.card,.notice,.kpi-ledger{border-radius:12px;margin-bottom:12px}
  .notice,.panel-head,.panel-body,.set-row,.drain-note{padding:12px}
  .panel-head{gap:6px}
  .panel-title-group{gap:6px;flex:1}
  .panel-title{font-size:15px}
  .panel-title-group .panel-meta{flex-basis:100%;font-size:11px}
  .set-row,.set-title{flex-wrap:wrap;gap:8px}
  .form-grid{grid-template-columns:minmax(0,1fr);gap:6px}
  .form-grid>label,.form-grid .reg-caption,.reg-node-info strong{font-size:var(--form-text)}
  .form-grid>label[for],.reg-caption{padding-top:8px}
  .form-grid>:first-child{padding-top:0}
  .main-wrap .form-grid>.uinput{max-width:100%}
  .main-wrap .form-grid .btn,.main-wrap .form-row .btn,.main-wrap .registration>.btn{font-size:13px;white-space:normal;line-height:1.35;height:auto;min-height:40px;padding:7px 10px}
  .reg-actions{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}
  .registration .reg-actions .btn{padding:6px 4px}
  .registration .reg-nodes,.registration #reg-submit-btn{width:100%;max-width:none}
  .registration #reg-submit-btn{min-height:44px;font-size:14px}
  .form-grid .reg-permission{align-items:flex-start}
  .form-grid .reg-permission input{margin-top:2px}
  .main-wrap :is(.btn,button:not(.seg-btn)){min-height:38px}
  .main-wrap :is(pre,code){max-width:100%;overflow-wrap:anywhere}
  .main-wrap pre{white-space:pre-wrap}
  .main-wrap :is(.chip,.tag-mono,.media-tag){white-space:normal;max-width:100%;overflow-wrap:anywhere}
  .chip .dot{flex:none}
  .kpi-ledger{grid-template-columns:repeat(2,minmax(0,1fr));gap:1px;background:var(--border-subtle);overflow:hidden}
  .kpi-ledger .kpi-cell{background:var(--bg-surface);padding:10px 12px;border:0;min-width:0}
  .kpi-cell:last-child:nth-child(odd){grid-column:1/-1;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .kpi-cell:last-child:nth-child(odd) :is(.kpi-val,.kpi-foot){margin:0}
  .kpi-cell:last-child:nth-child(odd) .kpi-foot{margin-left:auto}
  .kpi-val{font-size:20px}
  .kpi-label,.kpi-foot{line-height:1.45}
  .mobile-tools{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:0 0 12px}
  .lab-search{display:block;position:relative;box-sizing:border-box;width:100%;min-width:0;height:40px;overflow:hidden;overflow:clip;background:var(--bg-surface);border:1px solid var(--border-default);border-radius:9px}
  .lab-finder .lab-search{flex:1 1 0}
  .lab-search::before{content:"";position:absolute;left:11px;top:50%;width:15px;height:15px;transform:translateY(-50%);pointer-events:none;background:var(--text-secondary);-webkit-mask:var(--lab-lens) center/contain no-repeat;mask:var(--lab-lens) center/contain no-repeat;--lab-lens:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2' stroke-linecap='round'%3E%3Ccircle cx='10' cy='10' r='6.5'/%3E%3Cpath d='m15 15 5.5 5.5'/%3E%3C/svg%3E")}
  .lab-search:focus-within{outline:2px solid var(--accent);outline-offset:2px}
  /* 16px at focus to keep the mobile keyboard from zooming the page.
     Fit the input to the whole row at the view switch's 12.5px type size. */
  .main-wrap .lab-search input{position:absolute;left:0;top:0;width:128%;max-width:none;height:128%;min-height:0;margin:0;padding:0 12px 0 43.52px;transform:scale(.78125);transform-origin:top left;background:transparent;border:0;border-radius:0;outline:0;box-shadow:none;color:var(--text-primary);font-family:inherit;font-size:16px;font-weight:500;line-height:1.55;-webkit-appearance:none;appearance:none}
  .main-wrap .lab-search input::placeholder{font:inherit;color:var(--text-secondary);opacity:1}
  .lab-finder .btn{min-height:40px}
  .mobile-tools .server-jump{display:flex;align-items:center;gap:8px;width:100%;position:relative;min-height:40px;padding:0 11px;font-family:inherit;font-size:12.5px;font-weight:500;line-height:1.55;color:var(--text-secondary);background:var(--bg-surface);border:1px solid var(--border-default);border-radius:9px}
  .server-jump svg{width:15px;height:15px;flex:none;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
  .server-jump svg:last-of-type{margin-left:auto}
  .server-jump:focus-within{outline:2px solid var(--accent);outline-offset:2px}
  .server-jump:active{background:var(--bg-subtle)}
  .mobile-tools .server-jump select{position:absolute;inset:0;width:100%;height:100%;margin:0;opacity:0;cursor:pointer;font-family:inherit;font-size:16px}
  #mobile-empty{font-size:13px;color:var(--text-secondary)}
  .table-wrap[data-lab-scroll]{overflow:visible}
  :is([data-lab-scroll],.mobile-list) table.data-table,:is([data-lab-scroll],.mobile-list) tbody{display:block;width:100%;min-width:0}
  :is([data-lab-scroll],.mobile-list) thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
  :is([data-lab-scroll],.mobile-list) tbody tr{display:grid;align-items:center;gap:7px 10px;padding:13px 12px;border-bottom:1px solid var(--border-default);font-size:13px}
  :is([data-lab-scroll],.mobile-list) tbody tr:last-child{border-bottom:0}
  :is([data-lab-scroll],.mobile-list) table.data-table tbody tr td{display:block;padding:0!important;border:0;width:auto!important;min-width:0;white-space:normal;overflow-wrap:anywhere;line-height:1.5}
  [data-lab-scroll] td[colspan]{grid-column:1/-1}
  [data-lab-scroll^=gpu-] tr{grid-template-columns:minmax(0,1fr) minmax(0,1fr);grid-template-areas:"slot model" "state state" "mps mps" "memory memory" "load power"}
  [data-lab-scroll^=gpu-] td:nth-child(1):not([colspan]){grid-area:slot;color:var(--text-primary)!important;font-weight:650;font-size:15px}
  [data-lab-scroll^=gpu-] td:nth-child(2){grid-area:model;text-align:right;font-size:12px;color:var(--text-secondary)}
  [data-lab-scroll^=gpu-] td:nth-child(3){grid-area:state}
  [data-lab-scroll^=gpu-] td:nth-child(4){grid-area:mps}
  [data-lab-scroll^=gpu-] td:nth-child(5){grid-area:memory}
  [data-lab-scroll^=gpu-] td:nth-child(6){grid-area:load}
  [data-lab-scroll^=gpu-] td:nth-child(7){grid-area:power;font-size:12px}
  [data-lab-scroll^=gpu-] .meter-top{gap:4px;flex-wrap:wrap;align-items:center}
  [data-lab-scroll^=gpu-] .meter-top>.mono{margin-right:auto}
  [data-lab-scroll^=gpu-] .meter-top:before,[data-lab-scroll^=gpu-] td:nth-child(7):before,[data-lab-scroll=queue] td:before{font:12px/1.5 system-ui;color:var(--text-secondary)}
  [data-lab-scroll^=gpu-] td:nth-child(5) .meter-top:before{content:"显存"}
  [data-lab-scroll^=gpu-] td:nth-child(6) .meter-top:before{content:"核心负载"}
  [data-lab-scroll^=gpu-] td:nth-child(7):before{content:"功耗 ";display:inline-block;margin-right:5px}
  [data-lab-scroll^=gpu-] .host-sub{display:inline}
  [data-lab-scroll=queue] tr{grid-template-columns:auto minmax(0,1fr) auto;grid-template-areas:"jid who status" "name name name" "part part part" "node node node" "time time time" "mode mode mode" "res res res"}
  [data-lab-scroll=queue] tr[hidden]{display:none}
  [data-lab-scroll=queue] tr.job-paused{background:var(--warn-bg);box-shadow:inset 3px 0 var(--warn-dot)}
  [data-lab-scroll=queue] table.data-table tbody tr.job-paused td{background:transparent}
  [data-lab-scroll=queue] td:nth-child(1):not([colspan]){grid-area:jid;font-weight:600;color:var(--accent)}
  [data-lab-scroll=queue] td:nth-child(1):not([colspan]):before{content:"#"}
  [data-lab-scroll=queue] td:nth-child(2){grid-area:part}
  [data-lab-scroll=queue] td:nth-child(2):before{content:"分区"}
  [data-lab-scroll=queue] td:nth-child(3){grid-area:name;font-size:13px;font-weight:600}
  [data-lab-scroll=queue] td:nth-child(4){grid-area:who}
  [data-lab-scroll=queue] td:nth-child(5){grid-area:status;max-width:37vw}
  [data-lab-scroll=queue] td:nth-child(6){grid-area:time}
  [data-lab-scroll=queue] td:nth-child(6):before{content:"已用时间";margin-right:6px}
  [data-queue=running] td:nth-child(5):before{content:"已运行 ";min-width:0}
  [data-queue=running] td:nth-child(6):before{content:"预计剩余时间"}
  [data-queue=pending] td:nth-child(5):before{content:"提交 ";min-width:0}
  [data-queue=pending] td:nth-child(6):before{content:"累计排队"}
  [data-queue=pending] td:nth-child(6) .lab-timing+.lab-timing{margin-left:6px}
  [data-lab-scroll=queue] td:nth-child(7){grid-area:node}
  [data-lab-scroll=queue] td:nth-child(7):before{content:"节点"}
  [data-lab-scroll=queue] td:nth-child(8){grid-area:mode}
  [data-lab-scroll=queue] td:nth-child(8):before{content:"并行"}
  [data-queue=paused] td:nth-child(8):before,[data-queue=other] td:nth-child(8):before{content:"执行"}
  [data-queue=configuring] td:nth-child(8):before{content:"配置"}
  [data-queue=finishing] td:nth-child(8):before{content:"释放"}
  [data-lab-scroll=queue] td:nth-child(9){grid-area:res;text-align:left!important}
  [data-lab-scroll=queue] td:nth-child(9):before{content:"资源"}
  [data-lab-scroll=queue] td:before{display:inline-block;min-width:40px}
  [data-lab-scroll=queue] td:first-child:before{min-width:0}
  [data-lab-scroll] .td-sub{display:inline;margin-left:5px}
  .mobile-list tr{grid-template-columns:minmax(0,1fr);gap:6px}
  .mobile-list td[data-field]:before{content:attr(data-field);color:var(--text-secondary);font:12px/1.6 system-ui}
}
@media(max-width:760px){
  .mobile-list table.data-table tbody tr td[data-field]{display:block;white-space:normal!important}
  .mobile-list td[data-field]:before{display:block;margin-bottom:1px}
  .mobile-list td[data-field]>*{white-space:normal;overflow-wrap:anywhere}
  .mobile-list td[data-field]{padding-bottom:3px!important}
  /* Each model has one header, two pairs of resource weights and a ratio. */
  .billing-weights .panel-head{display:grid;grid-template-columns:minmax(0,1fr);gap:5px}
  .billing-weights .panel-title-group{gap:4px}
  .billing-weights .panel-head .panel-meta span{white-space:nowrap}
  .billing-weights .panel-head>.tag-mono{white-space:normal;justify-self:start;padding:0;border:0;line-height:1.5}
  .billing-weights .mobile-list tbody tr{grid-template-columns:repeat(6,minmax(0,1fr));gap:9px 12px;padding:12px}
  .billing-weights .mobile-list td[data-field]{grid-column:span 3;padding-bottom:0!important}
  .billing-weights .mobile-list td:first-child{grid-column:span 4}
  .billing-weights .mobile-list td:nth-child(2){grid-column:span 2}
  .billing-weights .mobile-list td[data-field]:before{font:11.5px/1.5 system-ui;color:var(--text-secondary)}
  .billing-weights .mobile-list td:first-child:before{display:none}
  .billing-weights .mobile-list td:first-child .tag-mono{font-size:12px;font-weight:600;color:var(--text-primary)}
  .billing-weights .mobile-list td:first-child .panel-meta{display:block;margin-top:4px}
  .billing-weights .mobile-list td:nth-child(2) strong{font-size:17px;line-height:1.3}
  .billing-weights .mobile-list td:nth-child(n+3){text-align:left!important}
  .billing-weights .mobile-list td:last-child{grid-column:1/-1;font-size:12px}
  .main-wrap .host-sub{display:inline}
  .host-top{flex-wrap:wrap;gap:2px 6px}
  .host-top .host-rhs{margin-left:auto}
  .mobile-tools:has(select[hidden]){display:none}
  .main-wrap .seg-ctrl :is(a,button){display:flex;justify-content:center;align-items:center}
  .app-header .icon-btn,.user-chip{height:34px}
  .app-header .nav-logout-form{height:100%}
  .main-wrap .kpi-foot,.main-wrap .panel-meta,.main-wrap .host-detail,.main-wrap .host-sub{color:var(--text-secondary)}
}
"""
COMMON_CSS += storage_view.CSS
COMMON_CSS += """
.storage-alert.notice-head{flex-wrap:nowrap;align-items:center;gap:12px;margin-bottom:0}
.storage-alert .notice-title{min-width:0;line-height:1.55;row-gap:4px;overflow-wrap:anywhere}
.storage-alert .storage-personal{font-weight:500;color:var(--text-secondary)}
.storage-alert .storage-link{flex:0 0 auto;margin-left:auto;white-space:nowrap;text-decoration:none}
.disk-detail{scroll-margin-top:118px}
.disk-detail:target{border-color:var(--accent)}
.disk-breakdown{margin-bottom:10px;line-height:1.6;overflow-wrap:anywhere}
@media(max-width:640px){.storage-alert .storage-personal{flex-basis:100%}.storage-alert .storage-link{padding:6px 9px}}
"""
COMMON_JS = """
<script>
(function(){
  const THEME_KEY = 'lab_ui_theme';
  try {
    const savedT = window.localStorage.getItem(THEME_KEY);
    document.documentElement.setAttribute('data-theme', savedT === 'light' ? 'light' : 'dark');
  } catch (e) {
    document.documentElement.setAttribute('data-theme', 'dark');
  }
  window.syncThemeBtn = function() {
    const cur = document.documentElement.getAttribute('data-theme') || 'dark';
    const lbl = document.getElementById('theme-lbl');
    if (lbl) lbl.textContent = cur === 'dark' ? '浅色' : '深色';
  };
  window.toggleLabTheme = function() {
    const cur = document.documentElement.getAttribute('data-theme') || 'dark';
    const next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    try { window.localStorage.setItem(THEME_KEY, next); } catch (e) {}
    window.syncThemeBtn();
  };

  const SID_KEY = 'lab_global_sid';
  function cookiesBlocked() {
    const marker = 'lab_cookie_probe=1';
    try {
      document.cookie = marker + '; Path=/; Max-Age=30; SameSite=Lax';
      const accepted = document.cookie.split(';').some(item => item.trim() === marker);
      document.cookie = 'lab_cookie_probe=; Path=/; Max-Age=0; SameSite=Lax';
      return !accepted;
    } catch (_) { return true; }
  }
  // Legacy webview sessions can use this tab. Stop persisting login tokens
  // in localStorage. Normal browsers use only the server's HttpOnly cookie.
  function storeSid(sid) {
    try { window.localStorage.removeItem(SID_KEY); } catch (_) {}
    try {
      for (const key of ['lab_sid_/account', 'lab_sid_/bind', 'lab_sid_/register']) {
        window.sessionStorage.removeItem(key);
      }
      if (sid === 'CLEAR') window.sessionStorage.removeItem(SID_KEY);
      else window.sessionStorage.setItem(SID_KEY, sid);
    } catch (_) {}
  }
  function getSavedSid() {
    try { return window.sessionStorage.getItem(SID_KEY) || ''; } catch (_) { return ''; }
  }
  const webview = cookiesBlocked();
  try {
    const legacy = window.localStorage.getItem(SID_KEY);
    if (!webview) storeSid('CLEAR');
    else if (legacy) storeSid(getSavedSid() || legacy);
  } catch (_) {}
  window.labReadSid = getSavedSid;
  function showInlineErr(form, msg) {
    let el = document.getElementById('lab-client-err');
    if (!el) {
      el = document.createElement('div');
      el.id = 'lab-client-err';
      el.className = 'notice err';
      const main = form.closest('dialog') || document.getElementById('lab-page-alerts')
        || document.querySelector('.main-wrap') || document.querySelector('.wrap');
      if (main) main.prepend(el);
    }
    el.textContent = msg;
    el.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  }
  function clearInlineErr() {
    const el = document.getElementById('lab-client-err');
    if (el) el.remove();
  }
  function validateForm(form, btn) {
    if (btn && btn.hasAttribute('formnovalidate')) return true;
    const fields = form.querySelectorAll('input, select, textarea');
    for (const f of fields) {
      if (f.disabled || f.type === 'hidden') continue;
      const val = (f.value || '').trim();
      if (f.hasAttribute('required') && !val) {
        f.focus();
        showInlineErr(form, '请填写必填项：' + (f.placeholder || f.name || '输入字段'));
        return false;
      }
      const ml = f.getAttribute('minlength');
      if (ml && val.length < parseInt(ml, 10)) {
        f.focus();
        showInlineErr(form, '输入长度不足（至少 ' + ml + ' 位）：' + (f.placeholder || f.name));
        return false;
      }
      const pat = f.getAttribute('pattern');
      if (pat && val) {
        try {
          if (!(new RegExp('^(?:' + pat + ')$').test(val))) {
            f.focus();
            showInlineErr(form, '格式不正确：' + (f.placeholder || f.name));
            return false;
          }
        } catch (e) {}
      }
    }
    return true;
  }
  async function submitFormAjax(form, btn) {
    clearInlineErr();
    if (!validateForm(form, btn)) return;
    const question = form.getAttribute('data-adm-confirm');
    if (question && !window.confirm(question)) return;
    const method = (form.getAttribute('method') || 'get').toLowerCase();
    const action = form.getAttribute('action') || window.location.pathname;
    if (new URL(action, window.location.href).origin !== window.location.origin) {
      showInlineErr(form, '操作地址无效，请刷新页面。');
      return;
    }

    if (method === 'get') {
      const params = new URLSearchParams();
      for (const el of form.elements) {
        if (!el.name || el.disabled) continue;
        if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) continue;
        const v = (el.value || '').trim();
        if (v) params.append(el.name, v);
      }
      const qs = params.toString();
      const target = new URL(action, window.location.href);
      target.search = qs;
      window.location.href = target.href;
      return;
    }

    const params = new URLSearchParams();
    for (const el of form.elements) {
      if (!el.name || el.disabled) continue;
      if (el.tagName === 'BUTTON' || el.type === 'submit' || el.type === 'button') continue;
      if ((el.type === 'checkbox' || el.type === 'radio') && !el.checked) continue;
      params.append(el.name, el.value);
    }
    if (btn && btn.name) {
      params.append(btn.name, btn.value || '');
    }

    const savedSid = getSavedSid();

    const oldHtml = btn ? btn.innerHTML : '';
    const diskScan = action === '/account/disk';
    if (diskScan) params.set('progressive', '1');
    const sharedSections = diskScan ? document.querySelectorAll('[data-shared-section]') : [];
    for (const section of sharedSections) section.hidden = true;
    if (btn) { btn.disabled = true; btn.textContent = diskScan ? '扫描中…' : '正在处理...'; }
    try {
      const send = () => fetch(action, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
          'X-Lab-Ajax': '1',
          'X-Lab-Session': savedSid,
          'X-Lab-Session-Mode': webview ? 'webview' : 'cookie'
        },
        body: params.toString(),
        credentials: 'same-origin'
      });
      let resp = await send();
      while (diskScan && resp.status === 202) {
        const token = resp.headers.get('X-Lab-Scan');
        const count = resp.headers.get('X-Lab-Count');
        const total = resp.headers.get('X-Lab-Total');
        if (!token || !form.isConnected) return;
        params.set('scan_token', token);
        params.set('scan_count', resp.headers.get('X-Lab-Progress') || count);
        const partial = await resp.text();
        if (partial && form.isConnected) {
          const page = new DOMParser().parseFromString(partial, 'text/html');
          const next = page.querySelector('.wrap');
          const wrap = document.querySelector('.wrap');
          if (!next || !wrap) throw new Error('磁盘页面返回不完整');
          const opened = Array.from(wrap.querySelectorAll('details[open] > summary'), e => e.textContent);
          wrap.innerHTML = next.innerHTML;
          for (const s of wrap.querySelectorAll('details > summary')) {
            if (opened.includes(s.textContent)) s.parentElement.open = true;
          }
          window.refreshLabMobile();
          focusDiskDetail();
          form = wrap.querySelector('form[action="/account/disk"]');
          if (!form) return;
          btn = form.querySelector('button[type="submit"]');
        }
        if (btn) { btn.disabled = true; btn.textContent = '扫描中 ' + (count || '0') + (total ? '/' + total : ''); }
        await new Promise(resolve => setTimeout(resolve, 3000));
        if (!form.isConnected) return;
        resp = await send();
      }
      if (diskScan && !resp.ok && !resp.headers.get('X-Lab-Redirect')) throw new Error('HTTP ' + resp.status);
      const newSid = resp.headers.get('X-Lab-Set-Sid');
      if (newSid) {
        storeSid(newSid);
      }
      const redir = resp.headers.get('X-Lab-Redirect');
      if (redir) {
        const next = new URL(redir, window.location.href);
        if (next.origin !== location.origin) throw new Error('无效的跳转地址');
        window.location.href = next.href;
        return;
      }
      if (!resp.ok && action==='/account/queue-view') throw new Error('HTTP '+resp.status);
      const htmlText = await resp.text();
      const doc = new DOMParser().parseFromString(htmlText, 'text/html');
      if (!resp.ok && window.labGuestError?.(form, doc)) return;
      const srcSt = doc.querySelector('head style'), dstSt = document.querySelector('head style');
      if (srcSt && dstSt && dstSt.textContent !== srcSt.textContent) dstSt.textContent = srcSt.textContent;
      const newWrap = doc.querySelector('.wrap');
      const curWrap = document.querySelector('.wrap');
      if (newWrap && curWrap) {
        curWrap.innerHTML = newWrap.innerHTML;
        window.refreshLabMobile();
        if (doc.title) document.title = doc.title;
        window.syncThemeBtn();
        if (typeof window.updateRegSubmitBtn === 'function') window.updateRegSubmitBtn();
        if (typeof window.autoTriggerDiskScan === 'function') window.autoTriggerDiskScan();
        if (!diskScan) window.scrollTo({top: 0, behavior: 'smooth'});
      } else {
        window.location.href = action;
      }
    } catch (err) {
      if (btn) { btn.disabled = false; btn.innerHTML = oldHtml; }
      if (diskScan) {
        for (const section of sharedSections) section.hidden = false;
        if (btn) btn.textContent = '重新扫描磁盘';
      }
      showInlineErr(form, '请求失败，请检查网络连接：' + err);
    }
  }

  document.addEventListener('click', function(e) {
    const btn = e.target && e.target.closest ? e.target.closest('form button') : null;
    if (!btn) return;
    if (btn.hasAttribute('data-mail-reset')) {
      for (const box of btn.form.querySelectorAll('.choices input[type="checkbox"]')) {
        box.checked = box.hasAttribute('data-mail-default');
      }
      btn.form.querySelector('[data-mail-feedback]').textContent = '已恢复默认选项，保存后生效。';
      return;
    }
    const t = (btn.getAttribute('type') || 'submit').toLowerCase();
    if (t === 'button' || t === 'reset') return;
    const form = btn.closest('form');
    if (!form) return;
    e.preventDefault();
    e.stopPropagation();
    submitFormAjax(form, btn);
  }, true);

  document.addEventListener('change', function(e) {
    if (e.target.matches('.mailwrap .choices input[type="checkbox"]')) {
      e.target.form.querySelector('[data-mail-feedback]').textContent = '';
    }
  });

  document.addEventListener('keydown', function(e) {
    if (e.isComposing || e.keyCode === 229 || e.key !== 'Enter') return;
    const el = e.target;
    if (!el || el.matches('textarea,button,select,input[type=checkbox],input[type=radio]')) return;
    const form = el.closest ? el.closest('form') : null;
    if (!form) return;
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"], button:not([type])');
    submitFormAjax(form, btn);
  }, true);

  window.copyText = function(id, btn) {
    const el = document.getElementById(id);
    if (!el) return;
    const txt = el.innerText || el.textContent || '';
    const done = function() {
      if (!btn) return;
      const old = btn.innerHTML; btn.textContent = '已复制';
      setTimeout(function(){ btn.innerHTML = old; }, 1500);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(txt).then(done).catch(function(){
        const ta = document.createElement('textarea');
        ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select();
        try { document.execCommand('copy'); done(); } catch (e) {}
        ta.remove();
      });
    } else {
      const ta = document.createElement('textarea');
      ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); done(); } catch (e) {}
      ta.remove();
    }
  };

  window.updateRegSubmitBtn = function() {
    const cbs = document.querySelectorAll('.reg-node-cb');
    if (!cbs.length) return;
    let cnt = 0;
    cbs.forEach(function(cb){ if (cb.checked) cnt++; });
    const btn = document.getElementById('reg-submit-btn');
    if (btn) {
      btn.textContent = cnt > 0 ? ('在选中的 ' + cnt + ' 台服务器创建新用户') : '请至少勾选 1 台服务器';
      btn.disabled = (cnt === 0);
      btn.style.opacity = cnt === 0 ? '0.5' : '1';
    }
  };
  window.setRegNodes = function(list) {
    const allow = new Set(list);
    document.querySelectorAll('.reg-node-cb').forEach(function(cb){
      const n = cb.name.replace('reg_node_', '');
      cb.checked = allow.has(n);
    });
    window.updateRegSubmitBtn();
  };

  function focusDiskDetail() {
    if (location.pathname !== '/account/disk' || !location.hash.startsWith('#disk-')) return;
    const panel = document.getElementById(location.hash.slice(1));
    if (panel && panel.classList.contains('disk-detail')) {
      requestAnimationFrame(() => panel.scrollIntoView({block:'start'}));
    }
  }

  window.autoTriggerDiskScan = function() {
    focusDiskDetail();
    const f = document.getElementById('disk-autoscan-form');
    if (f && f.getAttribute('data-autoscan') === '1') {
      f.setAttribute('data-autoscan', '0');
      submitFormAjax(f, f.querySelector('button[type="submit"]'));
    }
  };

  // Auto-restore session via X-Lab-Session when embedded webview blocks HTTP cookies
  document.addEventListener('DOMContentLoaded', async function() {
    window.syncThemeBtn();
    window.autoTriggerDiskScan();
    const path = window.location.pathname;
    const savedSid = getSavedSid();
    if (!savedSid || !webview || document.querySelector('.user-chip')) return;
    const requested = new URLSearchParams(window.location.search).get('next');
    const destination = path === '/login' && requested ? new URL(requested, location.href) : new URL(location.href);
    if (destination.origin !== location.origin) return;
    try {
      const resp = await fetch(destination, {
        method: 'GET',
        headers: {'X-Lab-Ajax': '1', 'X-Lab-Session': savedSid},
        credentials: 'same-origin'
      });
      const setSid = resp.headers.get('X-Lab-Set-Sid');
      if (setSid === 'CLEAR') { storeSid('CLEAR'); return; }
      if (!resp.ok) return;
      const htmlText = await resp.text();
      const doc = new DOMParser().parseFromString(htmlText, 'text/html');
      const srcSt = doc.querySelector('head style'), dstSt = document.querySelector('head style');
      if (srcSt && dstSt && dstSt.textContent !== srcSt.textContent) dstSt.textContent = srcSt.textContent;
      const newWrap = doc.querySelector('.wrap');
      const curWrap = document.querySelector('.wrap');
      if (newWrap && curWrap) {
        document.getElementById('lab-guest')?.close();
        curWrap.innerHTML = newWrap.innerHTML;
        if (doc.title) document.title = doc.title;
        if (path === '/login' && requested) history.replaceState(null, '', destination);
        window.refreshLabMobile();
        window.syncThemeBtn();
        if (typeof window.updateRegSubmitBtn === 'function') window.updateRegSubmitBtn();
        if (typeof window.autoTriggerDiskScan === 'function') window.autoTriggerDiskScan();
      }
    } catch (e) {}
  });
})();
</script>
"""


COMMON_JS += r"""<script>
(function(){
  const phone = matchMedia('(max-width:760px)');
  function prepare(){
    const live = document.querySelector('#dash-live,#jobs-live');
    if (live && !document.querySelector('#mobile-tools')) {
      const tools = document.createElement('div');
      tools.id='mobile-tools';
      tools.className='mobile-tools';
      live.before(tools);
      if(live.id==='dash-live'){
        tools.innerHTML=`<div class="server-jump">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="4" width="18" height="6" rx="1.5"/><rect x="3" y="14" width="18" height="6" rx="1.5"/><path d="M7 7h1m-1 10h1"/></svg>
          <span aria-hidden="true">快速定位服务器</span>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>
          <select aria-label="快速定位服务器"><option value="">快速定位服务器</option></select>
        </div>`;
        tools.querySelector('select').onchange=function(){
          const target=document.getElementById(this.value);
          if(target)target.scrollIntoView({block:'start'});
          this.selectedIndex=0;
        };
      }else{
        tools.innerHTML='<div class="lab-search"><input type="search" aria-label="搜索作业" placeholder="搜索作业号、用户、任务或节点" enterkeyhint="search" autocapitalize="none" spellcheck="false"></div><span role="status" id="mobile-empty" hidden>没有匹配的作业</span>';
        tools.querySelector('input').addEventListener('input',filterJobs);
      }
    }
    refreshMobile();
  }
  function filterJobs(){
    const input=document.querySelector('#mobile-tools input');
    if(!input)return;
    const q=phone.matches?input.value.trim().toLowerCase().replace(/^#/,''):'';
    let found=false;
    for(const tr of document.querySelectorAll('[data-lab-scroll="queue"] tbody tr')){
      tr.hidden=!!q&&!Array.from(tr.cells).some(td=>td.textContent.toLowerCase().includes(q));
      if(!tr.hidden)found=true;
    }
    for(const panel of document.querySelectorAll('.queue-section')){
      panel.hidden=!!q&&!panel.querySelector('tbody tr:not([hidden])');
    }
    document.getElementById('mobile-empty').hidden=!q||found;
  }
  function refreshMobile(){
    filterJobs();
    if(!phone.matches)return;
    const jump=document.querySelector('#mobile-tools select');
    if(jump){
      const panels=Array.from(document.querySelectorAll('[data-lab-scroll^="gpu-"]'));
      const keys=panels.map(el=>el.dataset.labScroll);
      panels.forEach((el,i)=>el.closest('.panel').id=keys[i]);
      if(jump.dataset.keys!==keys.join(',')){
        jump.options.length=1;
        for(const key of keys)jump.add(new Option(key.slice(4),key));
        jump.dataset.keys=keys.join(',');
        jump.hidden=!keys.length;
      }
    }
    for(const table of document.querySelectorAll('.table-wrap:not([data-lab-scroll]):not(.mobile-list) > table.data-table')){
      const head=table.tHead;
      if(!head||head.rows.length!==1||head.rows[0].cells.length<3||table.querySelector('[rowspan]'))continue;
      const fields=Array.from(head.rows[0].cells,c=>c.textContent.trim());
      for(const row of table.querySelectorAll('tbody tr')){
        if(row.cells.length===fields.length)Array.from(row.cells).forEach((c,i)=>c.dataset.field=fields[i]);
      }
      table.parentElement.classList.add('mobile-list');
    }
  }
  document.addEventListener('DOMContentLoaded',prepare);
  if(phone.addEventListener)phone.addEventListener('change',refreshMobile);
  else phone.addListener(refreshMobile);
  window.refreshLabMobile=prepare;
})();
</script>"""

COMMON_CSS += """
.queue-section[hidden]{display:none}
.queue-section .eta-warning{color:var(--warn-fg);white-space:nowrap}
.queue-section th:last-child{text-align:right}
"""
