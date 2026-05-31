"""RAG Architecture diagram — oapw (v4 final — tight canvas, full spread)."""
from PIL import Image, ImageDraw, ImageFont
import os

W, H   = 2600, 1150
BG     = (11, 24, 56)

BLUE   = (26,  86, 219)
TEAL   = ( 5, 183, 168)
PURPLE = (124, 58, 237)
ORANGE = (245, 158,  11)
GREEN  = ( 16, 185, 129)

WHITE  = (255, 255, 255)
LGRAY  = (185, 198, 220)
MGRAY  = (120, 138, 165)
XGRAY  = ( 90, 110, 145)

img  = Image.new("RGB", (W, H), BG)
draw = ImageDraw.Draw(img, "RGBA")

def font(size, bold=False):
    for p in [
        f"/System/Library/Fonts/{'SFPro-Bold' if bold else 'SFPro-Regular'}.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/Library/Fonts/Arial Bold.ttf" if bold else "/Library/Fonts/Arial.ttf",
    ]:
        if os.path.exists(p):
            try: return ImageFont.truetype(p, size)
            except: pass
    return ImageFont.load_default()

FT  = font(62, bold=True)
FS  = font(26)
FH  = font(32, bold=True)
FHS = font(21)
FTM = font(17, bold=True)
FM  = font(24, bold=True)
FD  = font(19)
FN  = font(16)
FB  = font(20, bold=True)
FL  = font(18)

def tw(t,f): return draw.textlength(t, font=f)
def th(t,f): b=draw.textbbox((0,0),t,font=f); return b[3]-b[1]

def ctext(text, cx, y, f, color=WHITE):
    draw.text((int(cx - tw(text,f)//2), y), text, font=f, fill=color)
    return th(text, f)

def rr(x0,y0,x1,y1,r,fill,alpha=255):
    draw.rounded_rectangle([x0,y0,x1,y1], radius=r, fill=fill+(alpha,))

def harrow(x0, y, x1):
    hs = 16
    draw.line([(x0,y),(x1-hs,y)], fill=LGRAY+(200,), width=3)
    draw.polygon([(x1,y),(x1-hs,y-hs//2),(x1-hs,y+hs//2)], fill=LGRAY+(220,))

def stage(cx, cy, color, term, mains, descs, note="", bw=330, bh=240):
    x0,y0 = cx-bw//2, cy-bh//2
    x1,y1 = cx+bw//2, cy+bh//2
    for off,a in [(14,12),(8,27),(3,46)]: rr(x0-off,y0-off,x1+off,y1+off,20,color,a)
    rr(x0,y0,x1,y1,13,color,230)
    rr(x0+2,y0+2,x1-2,y0+7,4,(255,255,255),50)
    y = y0+14
    ctext(term, cx, y, FTM, WHITE+(205,))
    y += th(term,FTM)+7
    draw.line([(x0+16,y),(x1-16,y)], fill=WHITE+(38,), width=1)
    y += 10
    for m in mains:
        ctext(m, cx, y, FM, WHITE)
        y += th(m,FM)+3
    y += 6
    for d in descs:
        ctext(d, cx, y, FD, LGRAY)
        y += th(d,FD)+3
    if note:
        y += 6
        ctext(note, cx, y, FN, XGRAY)

# ── Header ────────────────────────────────────────────────────────────────────
ctext("oapw  RAG  Architecture", W//2, 22, FT, WHITE)
ctext("Private Local AI  —  No data leaves your machine", W//2, 96, FS, LGRAY)

bw2=216; bh2=44; bx=W-bw2-42; by=28
rr(bx,by,bx+bw2,by+bh2,22,TEAL,215)
ctext("  LOCAL ONLY", bx+bw2//2, by+10, FB, WHITE)

# ── Section 1: Ingestion ──────────────────────────────────────────────────────
S1Y = 158
draw.line([(50,S1Y),(W-50,S1Y)], fill=LGRAY+(45,), width=1)
draw.text((60, S1Y+12), "①  INGESTION PIPELINE", font=FH, fill=WHITE)
draw.text((60, S1Y+52), "How Jira tickets and source code are transformed and stored  (runs once, re-run on sync)", font=FHS, fill=LGRAY)

BW1=370; BH1=240; GAP1=32
ingestion = [
    (BLUE,   "DATA SOURCES",
        ["Jira API", "Git Repos (SSH)"],
        ["7,427 tickets","12 Bitbucket repos"], ""),
    (TEAL,   "RAW TEXT EXTRACTION",
        ["ADF to Plain Text"],
        ["Jira: parse document format","Code: read source files"], "Strips HTML and ADF markup"),
    (PURPLE, "CHUNKING",
        ["Split into Chunks"],
        ["Jira: 1 ticket = 1 chunk","Code: 1 function = 1 chunk"], "Max 3,000 lines per chunk"),
    (ORANGE, "EMBEDDING MODEL",
        ["nomic-embed-text"],
        ["Runs locally via Ollama"], "Text converted to 768 numbers"),
    (GREEN,  "VECTOR STORAGE",
        ["ChromaDB"],
        ["Saved to disk permanently"], "26,118+ vectors indexed"),
]
TOTAL1 = len(ingestion)*BW1+(len(ingestion)-1)*GAP1
SX1 = (W-TOTAL1)//2+BW1//2
BY1 = S1Y+168

for i,(col,term,mains,descs,note) in enumerate(ingestion):
    cx = SX1+i*(BW1+GAP1)
    stage(cx, BY1, col, term, mains, descs, note, BW1, BH1)
    if i < len(ingestion)-1:
        harrow(cx+BW1//2+4, BY1, cx+BW1//2+GAP1-4)

# ── Section 2: Retrieval ──────────────────────────────────────────────────────
S2Y = BY1+BH1//2+52
draw.line([(50,S2Y),(W-50,S2Y)], fill=LGRAY+(45,), width=1)
draw.text((60, S2Y+12), "②  RETRIEVAL PIPELINE  (RAG)", font=FH, fill=WHITE)
draw.text((60, S2Y+52), "How the QA Agent retrieves knowledge and generates test plans  (runs on every query)", font=FHS, fill=LGRAY)

BW2=298; BH2=240; GAP2=26
retrieval = [
    (BLUE,   "USER QUERY",
        ["QA Goal"],
        ['"Test the payment flow"'], "Natural language input"),
    (ORANGE, "QUERY EMBEDDING",
        ["nomic-embed-text"],
        ["Same model as ingestion"], "Query -> 768-dim vector"),
    (GREEN,  "SEMANTIC SEARCH",
        ["ChromaDB"],
        ["Cosine Similarity Search"], "Top-K results by meaning"),
    (PURPLE, "CONTEXT INJECTION",
        ["Top-K Chunks"],
        ["Jira tickets + Code"], "Injected into LLM prompt"),
    (BLUE,   "LLM INFERENCE",
        ["qwen2.5:3b"],
        ["Runs locally via Ollama"], "Reasons -> generates plan"),
    (TEAL,   "ACTION / OUTPUT",
        ["Playwright"],
        ["Browser automation"], "Executes AI-generated steps"),
]
TOTAL2 = len(retrieval)*BW2+(len(retrieval)-1)*GAP2
SX2 = (W-TOTAL2)//2+BW2//2
BY2 = S2Y+168

for i,(col,term,mains,descs,note) in enumerate(retrieval):
    cx = SX2+i*(BW2+GAP2)
    stage(cx, BY2, col, term, mains, descs, note, BW2, BH2)
    if i < len(retrieval)-1:
        harrow(cx+BW2//2+4, BY2, cx+BW2//2+GAP2-4)

# ── Footer ────────────────────────────────────────────────────────────────────
FY = BY2+BH2//2+40
draw.line([(50,FY),(W-50,FY)], fill=LGRAY+(32,), width=1)

draw.text((60, FY+16), "KEY AI TERMS:", font=FTM, fill=MGRAY)
terms=[("RAG",TEAL),("Vector Embeddings",ORANGE),("Chunking",PURPLE),
       ("Vector DB",GREEN),("Semantic Search",GREEN),
       ("LLM Inference",BLUE),("Context Window",PURPLE),("Local / Private AI",TEAL)]
tx=300; ty=FY+14
for lbl,col in terms:
    lw=int(tw(lbl,FN))
    rr(tx,ty,tx+lw+20,ty+28,10,col,160)
    draw.text((tx+10,ty+5), lbl, font=FN, fill=WHITE)
    tx += lw+36

legend=[(BLUE,"Sources / LLM"),(ORANGE,"Embedding"),(GREEN,"Vector DB"),(PURPLE,"Processing"),(TEAL,"Extraction / Output")]
lx=W-590; ly=FY+14
rr(lx-12,ly-6,W-44,ly+42,10,(22,40,85),200)
ix=lx
for col,lbl in legend:
    rr(ix,ly+6,ix+16,ly+22,4,col,230)
    draw.text((ix+22,ly+4), lbl, font=FL, fill=LGRAY)
    ix += 22+int(tw(lbl,FL))+20

os.makedirs("docs", exist_ok=True)
img.save("docs/rag-architecture.png","PNG",dpi=(144,144))
print(f"Saved  docs/rag-architecture.png  {W}x{H}")
