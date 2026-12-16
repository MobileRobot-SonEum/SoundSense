import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

state = {}

STYLE = """body{margin:0;background:#141413;color:#ecebe6;
font:15px system-ui,"Malgun Gothic",sans-serif}
main{max-width:720px;margin:0 auto;padding:18px 16px 40px}
nav{display:flex;gap:8px;margin-bottom:18px}
nav a{padding:6px 12px;border:1px solid #33332f;border-radius:8px;
color:#9a9992;text-decoration:none;font-size:14px}
nav a.on{background:#1e1e1c;color:#ecebe6;border-color:#4cc29a}
h1{font-size:19px;margin:0 0 14px}
.big{font-size:30px;font-weight:600;padding:18px;border-radius:12px;
background:#1e1e1c;border:1px solid #33332f;text-align:center;margin-bottom:14px}
.big.on{color:#ff8f6b;border-color:#ff8f6b}
.big.off{color:#5c5c56}
table{width:100%;border-collapse:collapse}
td{padding:7px 0;border-bottom:1px solid #272724;font-size:14px}
td:first-child{color:#9a9992;width:42%}
td:last-child{font-family:ui-monospace,Menlo,monospace}
.top{color:#9a9992;font-size:13px;margin-bottom:14px}"""

SCRIPT = """const get=(o,p)=>p.split('.').reduce((a,k)=>a==null?null:a[k],o);
async function tick(){
  let s; try{ s=await (await fetch('/state')).json(); }catch(e){ return; }
  for(const el of document.querySelectorAll('[data-k]')){
    const v=get(s,el.dataset.k);
    if(el.dataset.yes!==undefined){
      el.textContent = v ? el.dataset.yes : el.dataset.no;
      el.className = 'big ' + (v ? 'on' : 'off');
    } else {
      el.textContent = (v===null||v===undefined||v==='') ? '-' : v;
    }
  }
}
setInterval(tick,300); tick();"""

TOP = ('<div class="top">노드 <span data-k="mic.node"></span>'
       ' / 패킷 <span data-k="mic.packets"></span>'
       ' / 유실 <span data-k="mic.lost"></span>'
       ' / 소리 들어온 지 <span data-k="mic.age_sec"></span>초</div>')


def rows(pairs):
    return "<table>" + "".join(
        f'<tr><td>{label}</td><td data-k="{key}"></td></tr>' for label, key in pairs
    ) + "</table>"


VIEWS = {
    "/": ("울음", TOP
          + '<div class="big" data-k="cry.crying" data-yes="울고 있습니다" data-no="조용합니다"></div>'
          + rows([("점수", "cry.score"), ("근거", "cry.reason"),
                  ("F0 (Hz)", "cry.f0"), ("대역비", "cry.band_ratio"),
                  ("주기성", "cry.periodicity"), ("운 지 (초)", "cry.for_sec"),
                  ("조용해진 지 (초)", "cry.quiet_sec"), ("판별기", "cry.model")])),
    "/locate": ("위치", TOP
                + '<div class="big" data-k="locate.side"></div>'
                + rows([("각도 (도)", "locate.theta"), ("신뢰도", "locate.conf"),
                        ("쓴 창 수", "locate.windows"), ("쌍 불일치 (샘플)", "locate.mismatch"),
                        ("잰 지 (초)", "locate.age_sec")])),
    "/gain": ("소리 조절", TOP
              + rows([("지금 증폭", "gain.shift"), ("노드가 쓰는 값", "gain.node_shift"),
                      ("상태", "gain.zone"), ("이유", "gain.why"),
                      ("피크 (%)", "mic.peak_pct"), ("깨짐", "gain.clips"),
                      ("남은 변경 횟수", "gain.left"), ("자동", "gain.on")])),
}


def page(path):
    title, body = VIEWS[path]
    nav = "".join(
        f'<a href="{p}" class="{"on" if p == path else ""}">{t}</a>'
        for p, (t, _) in VIEWS.items())
    return (f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
            f'<style>{STYLE}</style><main><nav>{nav}</nav><h1>{title}</h1>'
            f'{body}</main><script>{SCRIPT}</script>')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/state":
            body, kind = json.dumps(state, ensure_ascii=False).encode(), "application/json"
        elif path in VIEWS:
            body, kind = page(path).encode(), "text/html; charset=utf-8"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def start(port):
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
