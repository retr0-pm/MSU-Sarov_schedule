"""Bounded local typesetting worker. Reads JSON only, never opens a supplied image or font."""
import io
import json
import sys
from functools import lru_cache
from pathlib import Path

MARGIN = 32
PAD = 12
BLUE = "#deeaf6"
LIMIT = 6_000_000


def font_file(weight):
    name = f"LiberationSerif-{weight}.ttf"
    for folder in (Path(sys.prefix) / "table-assets", Path("/usr/share/fonts/truetype/liberation2"),
                   Path("/usr/share/fonts/truetype/liberation")):
        path = folder / name
        if path.is_file():
            return str(path)
    raise FileNotFoundError("Liberation Serif")


class Layout:
    def __init__(self, data):
        from PIL import ImageFont
        count = len(data["headers"])
        if not 1 <= count <= 8:
            raise ValueError("column count")
        personal = count == 1
        size = 38 if personal else 32
        self.fonts = [ImageFont.truetype(font_file(w), size, layout_engine=ImageFont.Layout.BASIC)
                      for w in ("Regular","Bold")]
        self.measure = lru_cache(2048)(self._measure)
        self.step = size + 6
        self.leading = [max(80, self.measure("№",False)+2*PAD),
                        max(self.measure(s,False) for s in ("00.00 – 00.00","воскресенье 00.00"))+2*PAD]
        if data["exams"]:
            self.leading[0] = self.leading[1]
        self.column = 920 if personal else min(560, (2710-sum(self.leading))//count, 408 + (5-count)*24)
        self.width = MARGIN*2 + sum(self.leading) + count*self.column
        self.max_height = min(3900, LIMIT//self.width, 9900-self.width) - 2*MARGIN
        self.headers = self.header(data)
        capacity = self.max_height - sum(h for h, _ in self.headers)
        if capacity < 4*self.step:
            raise ValueError("header exceeds page")
        self.pages = [[]]
        remaining = capacity
        for labels, cells in data["rows"]:
            left = [self.cell(width, [(s, False)],False) for width,s in zip(self.leading,labels)]
            body = [self.cell(c["span"]*self.column,c["lines"],True) for c in cells]
            height = self.height(left+body, 2)
            if height > remaining and self.pages[-1]:
                self.pages.append([])
                remaining = capacity
            # A single unusually long period can span pages. Repeat time and column labels.
            per_page = (capacity-12)//self.step
            if max(len(v) for _,v,_ in left)>per_page:
                raise ValueError("time exceeds page")
            while height > capacity:
                fragment = left + [(w,v[:per_page],a) for w,v,a in body]
                self.pages[-1].append((self.height(fragment),fragment))
                self.pages.append([])
                body = [(w,v[per_page:],a) for w,v,a in body]
                height = self.height(left+body, 2)
            self.pages[-1].append((height,left+body))
            remaining -= height

    def _measure(self, text, weight):
        x, _, right, _ = self.fonts[weight].getbbox(text)
        return right-x

    def wrap(self, text, weight, width):
        # Split an overlong token by measured prefixes too. Bound the shaping work per probe.
        line = ""
        for word in text.split():
            if line:
                candidate = line+" "+word
                if len(candidate) <= 256 and self.measure(candidate, weight) <= width:
                    line = candidate
                    continue
                yield line, weight
            while len(word)>256 or self.measure(word, weight)>width:
                low, high = 0, min(len(word),256)+1
                while low+1 < high:
                    mid = (low+high)//2
                    if self.measure(word[:mid], weight) <= width:
                        low = mid
                    else:
                        high = mid
                if not low:
                    raise ValueError("glyph exceeds cell")
                yield word[:low], weight
                word = word[low:]
            line = word
        yield line, weight

    def cell(self, width, parts, center):
        return width, [line for text,bold in parts for line in
                       self.wrap(text,bold,width-2*PAD)], center

    def height(self, cells, minimum=1):
        return 12 + self.step * max(minimum,max(len(lines) for _,lines,_ in cells))

    def header(self, data):
        first, second = [("",False),("День недели",False)], [("",False),(data["label"],False)]
        if data["exams"]:
            first, second = [("Сессия",True),("",False)], [("Дата",False),("Время",False)]
        cells = [self.cell(w,[v],False) for w,v in zip(self.leading,first)]
        names = [self.cell(w,[v],False) for w,v in zip(self.leading,second)]
        spans = []
        for dept,name in data["headers"]:
            if dept and spans and spans[-1][0] == dept:
                spans[-1][1] += self.column
            else:
                spans.append([dept,self.column])
            names.append(self.cell(self.column,[(name,False)],False))
        cells.extend(self.cell(w,[(s,True)],True) for s,w in spans)
        return [(self.height(row),row) for row in (cells,names)]

    def png(self, page):
        from PIL import Image, ImageDraw
        rows = self.headers+self.pages[page]
        height = sum(h for h,_ in rows)+MARGIN*2
        if self.width*height>LIMIT:
            raise ValueError("page overflow")
        image = Image.new("RGB",(self.width,height),"white")
        draw = ImageDraw.Draw(image)
        y = MARGIN
        for index,(h,cells) in enumerate(rows):
            x = MARGIN
            for width, lines, center in cells:
                draw.rectangle((x,y,x+width,y+h),fill=BLUE if index==1 else None,outline="black",width=1)
                for n,(text,bold) in enumerate(lines):
                    font = self.fonts[bold]
                    a,b,c,d = font.getbbox(text)
                    if c-a>width-2*PAD or d-b>self.step:
                        raise ValueError("text outside bounds")
                    dx = (width-(c-a))//2 if center else PAD
                    top = y+6+n*self.step
                    # Keep baselines aligned, including descenders and Cyrillic accents.
                    dy = min(max(self.step-9-font.getmetrics()[0]+b,0),self.step-(d-b))
                    draw.text((x+dx-a,top+dy-b),text,font=font,fill="black")
                x += width
            y += h
        buffer = io.BytesIO()
        image.save(buffer,format="PNG",compress_level=3)
        return buffer.getvalue()


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_AS,(128*1024**2,)*2)
    resource.setrlimit(resource.RLIMIT_CPU,(8,9))
    data, page = json.loads(sys.stdin.buffer.read(512*1024))
    layout = Layout(data)
    if not 0 <= page < len(layout.pages):
        raise ValueError("page")
    png = layout.png(page)
    if len(png)>4*1024**2:
        raise ValueError("PNG too large")
    sys.stdout.buffer.write(len(layout.pages).to_bytes(4,"big")+png)
