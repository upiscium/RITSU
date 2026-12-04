"""Shared look of every admin screen: one dark theme, no scripts, no external assets."""

BASE_CSS = """<style>
:root{color-scheme:dark;--bg:#12161d;--panel:#1a2029;--border:#2e3745;--text:#e3e8ef;
--muted:#9aa6b8;--link:#7fb0ff;--accent:#3b74d6;--input:#0f141b;--code:#0b0f15}
body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,sans-serif;line-height:1.45}
.wrap{padding:16px 24px}
h1{font-size:20px;margin:0 0 12px}h2{font-size:17px}h3{font-size:15px}
a{color:var(--link)}
input,textarea,select{background:var(--input);color:var(--text);border:1px solid var(--border);
border-radius:5px;padding:4px 7px;font:inherit}
input[type=checkbox],input[type=radio]{accent-color:var(--accent)}
button{font:inherit;padding:5px 12px;border:1px solid var(--border);border-radius:6px;
background:#232b37;color:var(--text);cursor:pointer}
button:hover{background:#2c3644}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover{background:#4a82e6}
table{border-collapse:collapse}
th,td{border:1px solid var(--border);padding:4px 9px;text-align:left}
th{background:var(--panel)}
pre{background:var(--code);padding:10px;border-radius:6px;overflow:auto;white-space:pre-wrap}
hr{border:0;border-top:1px solid var(--border)}
</style>"""
