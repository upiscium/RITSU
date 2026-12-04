"""Shared look of every admin screen: dark only, a starry night with NERV-style warning
panels (clipped corners, hazard stripes, Mincho headings). One stylesheet, no scripts, no
external assets: fonts are system fonts and the sky is drawn with gradients, so the strict
content security policy (style-src 'unsafe-inline', no img-src) still holds."""

BASE_CSS = """<style>
:root{color-scheme:dark;--bg:#05060d;--surface:rgba(10,12,26,.9);--panel:#0b0d1a;--line:#2f2a45;
--text:#ece8f2;--muted:#a79fb8;--accent:#ff9a1f;--lily:#d1122e;--eva:#8b5cf6;--ok:#b6ff2a;
--warn:#ffb020;--bad:#ff4d5e;--ok-bg:#172605;--warn-bg:#2e2006;--bad-bg:#3a0d14;--bar:#1c1b2b;
--code:#070916;--link:#ffb44d;--cut:16px;
--mincho:"Hiragino Mincho ProN","Yu Mincho","Noto Serif JP","Noto Serif CJK JP","MS PMincho",serif;
--mono:ui-monospace,SFMono-Regular,Menlo,monospace}
*{box-sizing:border-box}
html{background:var(--bg)}
body{margin:0;min-height:100vh;color:var(--text);position:relative;isolation:isolate;
font:15px/1.55 system-ui,"Hiragino Sans","Noto Sans JP",sans-serif;
background:radial-gradient(ellipse at 85% 0%,rgba(139,92,246,.2),transparent 55%),
radial-gradient(ellipse at 0% 100%,rgba(209,18,46,.15),transparent 55%),
linear-gradient(180deg,#02030a 0%,#070a1c 55%,#12060e 100%) fixed}
body::before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
background-image:radial-gradient(1.6px 1.6px at 12% 18%,#fff 50%,transparent 52%),
radial-gradient(1.3px 1.3px at 47% 63%,#cfd8ff 50%,transparent 52%),
radial-gradient(2px 2px at 78% 34%,#fff 50%,transparent 52%),
radial-gradient(1.3px 1.3px at 31% 86%,#ffe9d0 50%,transparent 52%),
radial-gradient(1.3px 1.3px at 90% 80%,#cfd8ff 50%,transparent 52%),
radial-gradient(1.3px 1.3px at 63% 8%,#fff 50%,transparent 52%),
radial-gradient(.9px .9px at 5% 55%,#fff 50%,transparent 52%);
background-size:263px 241px,197px 311px,379px 283px,233px 199px,419px 337px,151px 173px,307px 257px;
animation:twinkle 6s ease-in-out infinite alternate}
@keyframes twinkle{from{opacity:.55}to{opacity:1}}
@media(prefers-reduced-motion:reduce){body::before{animation:none}}
.wrap{padding:16px 24px;max-width:1500px;margin:0 auto}
.top{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;
padding:14px 24px 0}
.top .brand{font:800 1.25rem/1.2 var(--mincho);letter-spacing:.1em;color:var(--accent);
text-shadow:0 0 14px rgba(255,106,19,.4);border-left:5px solid var(--accent);padding-left:10px;
text-decoration:none}
.top nav{display:flex;gap:8px;flex-wrap:wrap}
.top nav a{border:1px solid var(--accent);background:rgba(8,10,22,.7);color:var(--accent);
padding:6px 16px;font:700 .9rem/1.3 var(--mincho);letter-spacing:.06em;text-decoration:none;
clip-path:polygon(0 0,calc(100% - 9px) 0,100% 9px,100% 100%,0 100%)}
.top nav a:hover{background:rgba(255,154,31,.14)}
.top nav a[aria-current=page]{background:var(--accent);color:#0a0a10}
.top form{margin:0}
h1{margin:0 0 14px;font:800 1.5rem/1.25 var(--mincho);letter-spacing:.06em;padding-left:12px;
border-left:5px solid var(--accent);text-shadow:0 0 14px rgba(209,18,46,.5)}
h2{margin:0 0 8px;font:700 1.1rem/1.4 var(--mincho);letter-spacing:.05em;color:var(--accent)}
h3{margin:14px 0 6px;font:700 1rem/1.4 var(--mincho);letter-spacing:.04em;color:var(--accent)}
a{color:var(--link)}
code{font-family:var(--mono);font-size:.92em;color:var(--accent)}
.muted{color:var(--muted);font-size:.9rem}
input,textarea,select{background:var(--code);color:var(--text);border:1px solid #4a3a60;
border-left:3px solid var(--eva);border-radius:0;padding:6px 9px;font:inherit}
input:focus-visible,textarea:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible{
outline:2px solid var(--ok);outline-offset:2px}
input[type=checkbox],input[type=radio]{accent-color:var(--accent)}
button{font:700 .92rem/1.3 var(--mincho);letter-spacing:.06em;padding:6px 16px;cursor:pointer;
background:rgba(255,154,31,.07);color:var(--accent);border:1px solid var(--accent);border-radius:0;
clip-path:polygon(0 0,calc(100% - 8px) 0,100% 8px,100% 100%,0 100%)}
button:hover{background:rgba(255,154,31,.18)}
button.primary{background:var(--accent);color:#0a0a10}
button.primary:hover{background:#ffb44d}
button.danger{color:#ff8da1;border-color:var(--lily);background:rgba(209,18,46,.08)}
button[disabled]{opacity:.55;cursor:not-allowed}
table{border-collapse:collapse}
th,td{border-bottom:1px solid var(--line);padding:5px 9px;text-align:left;overflow-wrap:anywhere}
th{color:var(--accent);font:700 .9rem var(--mincho)}
table[border]{border:0}
table[border] th,table[border] td{border:0;border-bottom:1px solid var(--line)}
pre{background:var(--code);border:1px solid var(--line);padding:10px;overflow:auto;white-space:pre-wrap}
hr{border:0;border-top:1px solid var(--line)}
.panel{position:relative;background:var(--surface);border:1px solid var(--accent);padding:14px 16px;
clip-path:polygon(0 0,calc(100% - var(--cut)) 0,100% var(--cut),100% 100%,0 100%);
box-shadow:inset 0 0 28px rgba(209,18,46,.07)}
.banner{position:relative;padding:14px 14px 10px;border:1px solid var(--accent);margin:0 0 12px;
background:var(--warn-bg);color:var(--warn)}
.banner::before{content:"";position:absolute;left:0;right:0;top:0;height:5px;
background:repeating-linear-gradient(-45deg,currentColor 0 7px,transparent 7px 14px)}
.badge{display:inline-block;padding:1px 10px;border:1px solid currentColor;font:800 .78rem var(--mincho);
letter-spacing:.08em;text-transform:uppercase}
</style>"""
