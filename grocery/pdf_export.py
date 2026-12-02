"""Portable photo list; invoked with the bundled PDF runtime, never retailer sessions."""
import io,json,sys,re,os
from pathlib import Path
from html import escape
from datetime import datetime
from zoneinfo import ZoneInfo
from PIL import Image as PILImage
from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,Image,KeepTogether
from reportlab.graphics.shapes import Drawing,Rect,PolyLine,Circle,String
from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
from reportlab.lib import colors
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont


class ProductPhoto(Image):
    def __init__(self, source, width, height, url):
        super().__init__(source,width=width,height=height)
        self.url=url

    def draw(self):
        super().draw()
        if self.url:
            self.canv.linkURL(self.url,(0,0,self.drawWidth,self.drawHeight),relative=1,thickness=0)


def product_photo(media, root):
    filename=media.get('cached_image') or ''
    if not re.fullmatch(r'[0-9a-f]{64}\.(?:webp|jpg|png)',filename):
        return None
    try:
        with PILImage.open(root/filename) as original:
            img=original.convert('RGBA')
        img.thumbnail((500,500))
        canvas=PILImage.new('RGB',img.size,'white')
        canvas.paste(img,mask=img.getchannel('A'))
        buf=io.BytesIO()
        canvas.save(buf,format='JPEG',quality=84,optimize=True)
        buf.seek(0)
    except (OSError,ValueError,PILImage.DecompressionBombError):
        return None
    width,height=img.size
    scale=min(112/width,116/height)
    url=media.get('primary_url') or ''
    return ProductPhoto(buf,width*scale,height*scale,url if url.startswith('https://') else None)


def diagram(geometry):
    width,height=geometry['size']
    graphic=Drawing(width,height)
    graphic.add(Rect(0,0,width,height,rx=9,ry=9,fillColor=colors.HexColor('#20332a'),strokeColor=None))
    line=[coordinate for x,y in geometry['path'] for coordinate in (x,height-y)]
    graphic.add(PolyLine(line,strokeWidth=2.3,strokeColor=colors.HexColor('#a8edba')))
    points=geometry['stops']
    loop=points[0]==points[-1]
    for i,(x,y) in enumerate(points):
        if loop and i==len(points)-1:
            continue
        label=('С / Ф' if loop else 'С') if i==0 else 'Ф' if i==len(points)-1 else str(i)
        fill=colors.HexColor('#a9d8fa' if i in (0,len(points)-1) else '#a8edba')
        graphic.add(Circle(x,height-y,10,fillColor=fill,strokeColor=colors.HexColor('#20332a')))
        graphic.add(String(x,height-y-3,label,textAnchor='middle',fontName='ListBold',fontSize=7,fillColor=colors.HexColor('#121d18')))
    return graphic


def build(data,media_root,output):
    candidates = [Path(p) for p in (os.environ.get('GROCERY_PDF_FONT_DIR'),
                  Path(__file__).resolve().parents[1] / '.runtime' / 'pdf-fonts',
                  '/usr/share/fonts/truetype/noto', '/usr/share/fonts/truetype/dejavu',
                  str(Path.home() / 'Library/Fonts'), '/Library/Fonts') if p]
    for folder in candidates:
        for family in ('NotoSans', 'DejaVuSans'):
            regular = folder / (family + ('-Regular.ttf' if family == 'NotoSans' else '.ttf'))
            bold = folder / (family + '-Bold.ttf')
            if regular.is_file() and bold.is_file():
                pdfmetrics.registerFont(TTFont('ListSans', str(regular)))
                pdfmetrics.registerFont(TTFont('ListBold', str(bold)))
                break
        else:
            continue
        break
    else:
        raise ValueError('Установите Noto Sans или DejaVu Sans и укажите GROCERY_PDF_FONT_DIR.')
    pdfmetrics.registerFontFamily('ListSans',normal='ListSans',bold='ListBold')
    styles=getSampleStyleSheet();base=ParagraphStyle('base',fontName='ListSans',fontSize=10,leading=14,textColor=colors.HexColor('#edf4ef'))
    small=ParagraphStyle('small',parent=base,fontSize=8,leading=11,textColor=colors.HexColor('#bfd1c5'))
    title=ParagraphStyle('title',parent=base,fontName='ListBold',fontSize=21,leading=27,spaceAfter=12)
    heading=ParagraphStyle('heading',parent=base,fontName='ListBold',fontSize=13,leading=18,spaceBefore=15,spaceAfter=8)
    def p(text,style=base):return Paragraph(text,style)
    story=[p(escape(data['name']),title)]
    plan=data.get('export_plan')
    stop_details=plan['stops'] if plan else []
    if plan:
        by_id={x['id']:x for x in data['items']}
        groups=[(stop['store'],[by_id[row['id']] for row in stop['items']]) for stop in plan['stops']]
        count=sum(len(rows) for _,rows in groups)
        total=round(sum(x['purchase_quote']['total_rub'] for _,rows in groups for x in rows),2)
        if count!=plan['item_count'] or total!=plan['total_rub']:
            raise ValueError('Состав маршрута отличается от экспортируемых позиций')
        route=data['route']
        pickup='Покупки в зале' if route['purchase_mode']=='in_store' else 'Покупки и самовывоз'
        created=datetime.fromisoformat(route['calculated_at']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M МСК')
        story.extend([p(escape(plan['label']),heading),
                      p(f'{pickup} · {count} поз. · {total:.2f} ₽ · {plan["distance_m"]/1000:.2f} км пешком'),
                      p(f'Расчёт {created}. Цены и остатки относятся к наблюдениям каталога.',small),
                      p(f'<a href="{escape(plan["map_url"],quote=True)}" color="#a9d8fa">Открыть карту маршрута</a>')])
        if plan.get('geometry'):
            story.extend([Spacer(1,8),diagram(plan['geometry']),p('Схема пешеходного пути · С — старт, Ф — финиш.',small)])
        if plan.get('trip_seconds') is not None:
            story.append(p(f"Около {round(plan['trip_seconds']/60)} мин с заходами.",small))
    else:
        groups_by_store={}
        for x in data['items']:
            if not x.get('selected',True) or x.get('purchased',False):
                continue
            o=x['offer'];store=o.get('store') or {}
            groups_by_store.setdefault((o['source'],store.get('id')),[]).append(x)
        groups=[(rows[0]['offer'].get('store') or {},rows) for rows in groups_by_store.values()]
        story.append(p('Снимок выбранных покупок. Цена относится к указанному времени.',small))
    for number,(s,rows) in enumerate(groups,1):
        stop_heading=[
            p(f"{number}. {escape(s.get('name') or rows[0]['offer']['source'])}",heading),
            p(escape(s.get('address') or 'Адрес неизвестен'),small),
        ]
        if stop_details:
            stop=stop_details[number-1]
            detail=[]
            if stop.get('arrival_at'):
                arrival=datetime.fromisoformat(stop['arrival_at']).astimezone(ZoneInfo('Europe/Moscow')).strftime('%H:%M')
                detail.append('Приход около '+arrival+' МСК')
            if stop.get('extra_distance_m') is not None:
                detail.append(f"Крюк +{stop['extra_distance_m']} м")
            if stop.get('reason_item'):
                detail.append('Зайти за '+stop['reason_item'])
            if detail:stop_heading.append(p(escape(' · '.join(detail)),small))
            notes=[stop.get('opening_note'),(stop.get('access') or {}).get('note')]
            if any(notes):stop_heading.append(p(escape(' · '.join(filter(None,notes))),small))
            if (stop.get('hours_source') or '').startswith('https://'):
                stop_heading.append(p(f'<a href="{escape(stop["hours_source"],quote=True)}" color="#a9d8fa">Источник часов</a>',small))
            if stop.get('known_market_saving_rub') is not None:
                value=stop['known_market_saving_rub']
                prefix='Экономия по сопоставимым ценам' if value>=0 else 'Дороже сопоставимых цен на'
                stop_heading.append(p(f"{prefix} {abs(value):.2f} ₽",small))
        for x in rows:
            o=x['offer']
            photo=product_photo(x.get('media') or {},media_root)
            quote=x['purchase_quote']
            bundle=(o.get('quantity_promotion') or {}).get('bundle_total_rub') is not None
            text=[p('<b>'+escape(o['name'])+'</b>')]
            package=x.get('package_info') or {}
            if package.get('amount') and package.get('unit') in {'g','ml','piece'}:
                unit={'g':'г','ml':'мл','piece':'шт.'}[package['unit']]
                text.append(p(f"Фасовка {package['amount']:g} {unit}",small))
            if quote['total_rub'] is not None:
                unit='в среднем за упаковку' if bundle and quote['applies'] else 'за упаковку'
                text.append(p(f"<b>{quote['unit_rub']:.2f} ₽</b> {unit} · {x['quantity']} шт. · {quote['total_rub']:.2f} ₽ всего"))
            if condition:=quote['conditional']:
                single=quote['single_unit_rub']
                if single is not None:
                    text.append(p(f"Одна упаковка {single:.2f} ₽",small))
                card=' · по карте' if condition['requires_loyalty'] else ''
                prefix='Набор из' if condition['set_only'] else 'От'
                text.append(p(f"{prefix} {condition['minimum']} шт. · {condition['minimum_total_rub']:.2f} ₽ за набор{card}",small))
            if quote['actual_discount_percent']:
                text.append(p(f"Скидка для этого количества {quote['actual_discount_percent']:g}%",small))
            observed=datetime.fromisoformat(o['observed_at'].replace('Z','+00:00')).astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M МСК')
            text.append(p(escape(x.get('observation',{}).get('label','Время цены'))+' - '+observed,small))
            if quote['requires_loyalty']:text.append(p('Нужна карта сети',small))
            if x.get('anomalous_price'):text.append(p('Необычно низкая цена: обязательно перепроверьте',small))
            if x.get('comparison',{}).get('relation')=='other_store':text.append(p('Другой филиал относительно первоначального желания.',small))
            label=(x.get('nutrition_summary') or {}).get('label') or {}
            basis={'100g':'100 г','100ml':'100 мл'}.get(label.get('basis'))
            if basis:
                values=' · '.join(f'{name} {label[key]:g}' for key,name in
                                  [('kcal','ккал'),('protein','Б'),('fat','Ж'),('carbs','У')] if label.get(key) is not None)
                if values:
                    text.append(p(f'На {basis} · {values}',small))
            text.append(p('Куплено: [   ]',small))
            table=Table([[photo or p('Фото точной упаковки недоступно',small),text]],colWidths=[128,372]);table.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),12),('LINEBELOW',(0,0),(-1,-1),.4,colors.HexColor('#536b5e'))]))
            story.append(KeepTogether([*stop_heading,table]))
            stop_heading=[]
    if plan:
        alternatives=[entry for entry in plan.get('alternatives',[]) if entry['options']]
        if alternatives:
            story.append(p('Запасные варианты в том же магазине',heading))
            for entry in alternatives:
                story.append(p('Если нет «'+escape(entry['name'])+'»',small))
                for row in entry['options']:
                    offer=row['offer'];quote=row['purchase_quote']
                    card=' · по карте' if quote['requires_loyalty'] else ''
                    ingredients=offer.get('ingredients')
                    story.append(p(escape(f"{offer['name']} · {quote['unit_rub']:.2f} ₽ за шт.{card}"),small))
                    if ingredients:story.append(p('Состав · '+escape(ingredients),small))
        optional=data['route'].get('optional_stops',[])
        if optional:
            story.append(p('Необязательные заходы',heading))
            for entry in optional:
                reason=(entry['access']['note'] if entry['reason']=='restricted_access'
                        else (data.get('route_reasons') or {}).get(entry['reason'],''))
                story.append(p(escape(' · '.join(filter(None,(entry['store'].get('name'),entry['store'].get('address'),reason)))),small))
    def footer(canvas,doc):
        canvas.setFillColor(colors.HexColor('#121d18'));canvas.rect(0,0,595,842,fill=1,stroke=0)
        canvas.setFont('ListSans',8);canvas.setFillColor(colors.HexColor('#bfd1c5'));canvas.drawString(45,28,'Продукты рядом · сведения из каталогов и журнала покупок');canvas.drawRightString(550,28,str(doc.page))
    SimpleDocTemplate(str(output),pagesize=(595,842),rightMargin=45,leftMargin=45,topMargin=38,bottomMargin=45,title=data['name']).build(story,onFirstPage=footer,onLaterPages=footer)

if __name__=='__main__':build(json.load(sys.stdin),Path(sys.argv[1]),Path(sys.argv[2]))
