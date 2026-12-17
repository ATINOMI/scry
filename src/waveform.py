"""Self-contained local waveform report with pixel-bucket extrema."""
import csv
import json
import math
from pathlib import Path
from capture import METADATA


def render(source, destination, *, allow_single=False, overview=None):
    if Path(destination).suffix.lower() != ".html":
        raise ValueError("Expected new .html output")
    with open(source, encoding="utf-8-sig", newline="") as f:
        header = f.readline()
        f.seek(0)
        rows = csv.reader(f, delimiter="\t" if "\t" in header else ";" if ";" in header else ",")
        names = next(rows)
        t = next((i for i, n in enumerate(names) if n.strip().lower().startswith(("time", "t ["))), None)
        if t is None or len(names) <= t + 1:
            raise ValueError("Need Time and numeric channels")
        names = names[t:]
        row_length = len(names) + t
        if len(names) > len(METADATA) + 1 and names[-len(METADATA):] == METADATA:
            names = names[:-len(METADATA)]
        columns = [[] for _ in names]
        if overview:
            count = sum(1 for row in rows if row)
            width = max(1, (count + overview - 1) // overview)
            f.seek(0)
            next(rows)
        total = 0
        previous = None
        for row in rows:
            if not row:
                continue
            if len(row) != row_length:
                raise ValueError("Ragged CSV")
            stamp = float(row[t])
            if not math.isfinite(stamp) or (previous is not None and stamp < previous):
                raise ValueError("Expected nondecreasing time")
            previous = stamp
            values = [stamp]
            for token in row[t+1:t+len(names)]:
                try:
                    value = float(token)
                except ValueError:
                    value = math.nan
                values.append(value if math.isfinite(value) else None)
            if overview:
                if total % width == 0:
                    extrema = [None] * (2 * len(values))
                    first = (total, values)
                for i, value in enumerate(values[1:], 1):
                    if value is None:
                        continue
                    lo, hi = 2*i, 2*i+1
                    if extrema[lo] is None or value < extrema[lo][1][i]:
                        extrema[lo] = total, values
                    if extrema[hi] is None or value > extrema[hi][1][i]:
                        extrema[hi] = total, values
            total += 1
            if overview:
                if total % width and total != count:
                    continue
                selected = dict(pair for pair in extrema if pair)
                selected[first[0]] = first[1]
                selected[total-1] = values
                points = (selected[k] for k in sorted(selected))
            else:
                points = (values,)
            for point in points:
                for col, value in zip(columns, point):
                    col.append(value)
        if overview and total != count:
            raise ValueError("CSV changed during overview")
    if not columns[0]:
        raise ValueError("No samples")
    if len(columns[0]) == 1 and not allow_single:
        raise ValueError("Need at least two samples")
    data = json.dumps([names, columns], separators=(",", ":")).replace("<", r"\u003c")
    with open(destination, "x", encoding="utf8") as out:
        out.write(PAGE.replace("__DATA__", data))
    result = dict(file=str(Path(destination).resolve()), samples=len(columns[0]), channels=names[1:])
    if overview:
        result.update(samples=total, plotted=len(columns[0]))
    return result


PAGE = r"""<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenOCD · 波形</title>
<style>
body{background:#101821;color:#e6edf3;font:15px system-ui;margin:3vw}
header,nav{display:flex;flex-wrap:wrap;align-items:center;gap:16px;margin-bottom:16px}
b{font:600 18px monospace}small{color:#a8bed0}button,label{background:#1b2a39;color:inherit;border:1px solid #385067;border-radius:6px;padding:7px 12px;cursor:pointer}
canvas{width:100%;display:block;cursor:crosshair;touch-action:none}output{font:14px monospace;white-space:pre-wrap}
</style>
<header><b>OpenOCD / 波形</b><small id="range"></small><button id="reset">全览</button>
<small>滚轮缩放 · 拖动平移 · 移动读数 · 每通道独立纵轴</small></header>
<nav></nav><canvas></canvas><output></output>
<script>
const [names,cols]=__DATA__, times=cols[0], N=times.length;
const c=document.querySelector('canvas'), ctx=c.getContext('2d'), channel=[], colors=['#63e2c6','#ffb960','#8aaaff','#f88fa5'];
let a=0,b=N-1,drag=null,px=null;
names.slice(1).forEach((n,i)=>{
 const label=document.createElement('label'),box=document.createElement('input');
 box.type='checkbox';box.checked=i<6;box.onchange=draw;channel.push(box);
 label.append(box,document.createTextNode(n));label.style.color=colors[i%4];document.querySelector('nav').append(label);
});
function nearest(x){
 let l=a,h=b,t=times[a]+Math.max(0,Math.min(1,(x-92)/(c.clientWidth-108)))*(times[b]-times[a]);
 while(l<h){let m=(l+h)>>1;if(times[m]<t)l=m+1;else h=m}
 return l>a&&t-times[l-1]<times[l]-t?l-1:l;
}
function draw(){
 const ids=channel.map((v,i)=>v.checked?i+1:0).filter(Boolean),w=c.clientWidth,h=170*ids.length+34,r=devicePixelRatio||1;
 c.style.height=h+'px';c.width=w*r;c.height=h*r;ctx.scale(r,r);ctx.font='12px monospace';
 const x=j=>times[a]===times[b]?(w+76)/2:92+(w-108)*(times[j]-times[a])/(times[b]-times[a]);
 document.querySelector('#range').textContent=(b-a+1)+' / '+N+'  ·  '+names[0]+'  '+times[a]+' — '+times[b];
 ctx.fillStyle='#152331';ctx.fillRect(0,0,w,h);
 for(let k=N===1?3:0;k<=6;k+=N===1?7:1){
  const p=92+k*(w-108)/6;ctx.fillStyle='#294050';ctx.fillRect(p,0,1,h-30);
  ctx.fillStyle='#bcd1de';ctx.fillText(Number((times[a]+(times[b]-times[a])*k/6).toPrecision(6)),Math.min(w-68,p),h-9)
 }
 ids.forEach((i,z)=>{
  let lo=Infinity,hi=-Infinity,v=cols[i],top=z*170;
  for(let j=a;j<=b;j++)if(v[j]!=null){lo=Math.min(lo,v[j]);hi=Math.max(hi,v[j])}
  ctx.strokeStyle=ctx.fillStyle=colors[(i-1)%4];ctx.fillText(names[i],12,top+16);
  if(lo>hi)return;ctx.fillText(hi.toPrecision(5),10,top+39);ctx.fillText(lo.toPrecision(5),10,top+151);
  const y=t=>top+92-118*((t-lo)/(hi-lo||1)-(hi===lo?0:.5));
  if(N===1){ctx.fillRect(x(0)-3,y(v[0])-3,6,6);return}
  ctx.beginPath();let start=true;
  for(let j=a;j<=b;){
   if(v[j]==null){start=true;j++;continue}
   const p=Math.floor(x(j)),first=v[j];let low=first,high=first;
   do{low=Math.min(low,v[j]);high=Math.max(high,v[j]);j++}while(j<=b&&v[j]!=null&&Math.floor(x(j))===p);
   if(start)ctx.moveTo(p,y(first));else ctx.lineTo(p,y(first));
   ctx.lineTo(p,y(low));ctx.lineTo(p,y(high));ctx.lineTo(p,y(v[j-1]));start=false;
  }ctx.stroke()
 });
 const j=nearest(px??92);ctx.fillStyle='#ffffff85';ctx.fillRect(x(j),0,1,h-30);
 document.querySelector('output').textContent=[0,...ids].map(i=>names[i]+' = '+(cols[i][j]??'—')).join('   ');
}
function view(left,n){if(N===1)return;n=Math.max(1,Math.min(N-1,n));a=Math.max(0,Math.min(N-1-n,left));b=a+n;draw()}
c.onwheel=e=>{e.preventDefault();if(N===1)return;let j=nearest(e.offsetX),n=Math.ceil((b-a)*(e.deltaY>0?1.4:.65));if(e.deltaY<0&&n===b-a)n--;view(j-Math.round((j-a)*n/(b-a)),n)};
c.onpointerdown=e=>{drag=[e.offsetX,a];c.setPointerCapture(e.pointerId)};
c.onlostpointercapture=()=>drag=null;
c.onpointermove=e=>{px=e.offsetX;if(drag)view(drag[1]-Math.round((px-drag[0])*(b-a)/(c.clientWidth-108)),b-a);else draw()};
document.querySelector('#reset').onclick=()=>view(0,N-1);window.onresize=draw;draw();
</script></html>"""

