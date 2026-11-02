"""Genera los datos FICTICIOS de ejemplo: catálogo del kiosco y listas de proveedores
en Excel, PDF e imagen, más un aviso escolar (caso fuera de tema).

    python scripts/make_sample_data.py
"""
from pathlib import Path

from openpyxl import Workbook
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "sample"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

# product_id, nombre, costo unitario actual, precio de venta actual (ARS)
CATALOG = [
    ("P001", "Alfajor Guaymallén negro", 350, 510),
    ("P002", "Alfajor Guaymallén blanco", 350, 510),
    ("P003", "Alfajor Jorgito chocolate", 600, 870),
    ("P004", "Alfajor Terrabusi triple", 900, 1310),
    ("P005", "Chocolate Arcor con leche 25 g", 700, 1020),
    ("P006", "Turrón Arcor 25 g", 300, 440),
    ("P007", "Bon o Bon leche", 380, 560),
    ("P008", "Chicle Beldent menta", 500, 730),
    ("P009", "Barra de cereal Mix", 450, 660),
    ("P010", "Galletitas Oreo 118 g", 1400, 2030),
    ("P011", "Galletitas Terrabusi Variedad 400 g", 2600, 3770),
    ("P012", "Galletitas Criollitas", 1500, 2180),
    ("P013", "Papas Lay's clásicas 40 g", 1300, 1890),
    ("P014", "Palitos salados 50 g", 600, 870),
    ("P015", "Coca-Cola 500 ml", 1300, 1890),
    ("P016", "Sprite 500 ml", 1250, 1820),
    ("P017", "Agua Villavicencio sin gas 500 ml", 800, 1160),
    ("P018", "Jugo Cepita naranja 200 ml", 650, 950),
    ("P019", "Levité pomelo 500 ml", 1000, 1450),
    ("P020", "Gatorade manzana 500 ml", 1600, 2320),
    ("P021", "Medialuna", 250, 370),
    ("P022", "Factura surtida", 280, 410),
    ("P023", "Sándwich de miga jamón y queso", 700, 1020),
    ("P024", "Budín individual", 900, 1310),
    ("P025", "Chipá 100 g", 600, 870),
    ("P026", "Yogur bebible frutilla 200 ml", 700, 1020),
]

LIST_XLSX = [  # Distribuidora de golosinas (ficticia)
    ("GN-101", "ALF GUAYMALLEN NEGRO", "x1", 380),
    ("GN-102", "ALF GUAYMALLEN BCO", "x1", 350),
    ("GN-140", "ALFAJOR JORGITO CHOC", "caja x6", 3900),
    ("GN-210", "TURRON ARCOR 25G", "caja x50", 16000),
    ("GN-215", "BON O BON LECHE", "caja x30", 12000),
    ("GN-300", "BELDENT MENTA", "caja x20", 10000),
    ("GN-220", "CHOC. ARCOR LECHE 25G", "x1", 760),
    ("GN-410", "OREO 118GR", "x1", 1500),
    ("GN-505", "PAPAS LAYS CLASICAS 40G", "x1", 1350),
    ("GN-230", "MANTECOL 40G", "x1", 900),
]
LIST_PDF = [  # Mayorista de bebidas (ficticio)
    ("Coca Cola 500cc", "pack x6", 8400),
    ("Sprite 500cc", "pack x6", 7500),
    ("Agua Villavicencio s/gas 500", "pack x12", 10200),
    ("Cepita naranja 200", "pack x18", 12600),
    ("Levité pomelo 500", "pack x6", 6300),
    ("Gatorade manzana 500", "pack x6", 10200),
    ("Pepsi 500cc", "pack x6", 7800),
    ("Fanta naranja 500", "pack x6", 7600),
]
LIST_PNG = [  # Panificadora (ficticia)
    ("Medialunas", "docena", 3360),
    ("Facturas surtidas", "docena", 3600),
    ("Sándwich de miga J y Q", "unidad", 760),
    ("Budín individual", "unidad", 950),
    ("Chipá 100 g", "bolsita", 600),
    ("Pan dulce 500 g", "unidad", 4500),
]


def write_catalog():
    lines = ["product_id;name;current_cost;current_price"]
    lines += [f"{p};{n};{c};{v}" for p, n, c, v in CATALOG]
    (OUT / "catalog.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_xlsx():
    wb = Workbook()
    ws = wb.active
    ws.title = "Lista noviembre"
    ws.append(["DISTRIBUIDORA GOLOSINAS DEL NORTE (ficticia) - Lista de precios nov-2026"])
    ws.append([])
    ws.append(["N°", "Código", "Descripción", "Presentación", "Precio $"])
    for i, row in enumerate(LIST_XLSX, start=1):
        ws.append([i, *row])
    wb.save(OUT / "lists" / "golosinas_norte_2026-11.xlsx")


def write_pdf():
    c = canvas.Canvas(str(OUT / "lists" / "bebidas_sur_2026-11.pdf"), pagesize=A4)
    w, h = A4
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, h - 60, "MAYORISTA BEBIDAS DEL SUR (ficticio)")
    c.setFont("Helvetica", 10)
    c.drawString(50, h - 78, "Lista de precios vigente desde el 01/11/2026 - precios por bulto")
    y = h - 115
    c.setFont("Helvetica-Bold", 10)
    for x, t in ((50, "N°"), (80, "Producto"), (330, "Bulto"), (430, "Precio bulto $")):
        c.drawString(x, y, t)
    c.setFont("Helvetica", 10)
    for i, (prod, bulk, price) in enumerate(LIST_PDF, start=1):
        y -= 20
        for x, t in ((50, str(i)), (80, prod), (330, bulk), (430, f"{price:,}".replace(",", "."))):
            c.drawString(x, y, t)
    c.save()


def write_png():
    img = Image.new("RGB", (900, 520), "white")
    d = ImageDraw.Draw(img)
    big, reg = ImageFont.truetype(FONT_BOLD, 30), ImageFont.truetype(FONT, 24)
    d.text((40, 30), "Panificadora La Espiga (ficticia)", font=big, fill="black")
    d.text((40, 80), "Precios noviembre - pedidos por WhatsApp", font=reg, fill="black")
    y = 140
    for x, t in ((40, "N°"), (110, "Producto"), (520, "Venta por"), (720, "Precio")):
        d.text((x, y), t, font=ImageFont.truetype(FONT_BOLD, 24), fill="black")
    d.line((40, y + 34, 860, y + 34), fill="black", width=2)
    for i, (prod, unit, price) in enumerate(LIST_PNG, start=1):
        y += 50
        for x, t in ((40, str(i)), (110, prod), (520, unit), (720, f"$ {price:,}".replace(",", "."))):
            d.text((x, y), t, font=reg, fill="black")
    img.save(OUT / "lists" / "panificadora_2026-11.png")


def write_school_notice():
    img = Image.new("RGB", (900, 420), "white")
    d = ImageDraw.Draw(img)
    big, reg = ImageFont.truetype(FONT_BOLD, 30), ImageFont.truetype(FONT, 24)
    d.text((40, 30), "Escuela N° 000 (ficticia) - Circular 14", font=big, fill="black")
    text = [
        "Se informa a las familias que el viernes 7 de noviembre",
        "se realizará el acto por el Día de la Tradición a las 10 h.",
        "Los alumnos de 4° grado deben asistir con ropa gaucha.",
        "Habrá venta de empanadas organizada por la cooperadora.",
        "La Dirección",
    ]
    for i, t in enumerate(text):
        d.text((40, 110 + i * 50), t, font=reg, fill="black")
    img.save(OUT / "lists" / "circular_escuela.png")


if __name__ == "__main__":
    (OUT / "lists").mkdir(parents=True, exist_ok=True)
    write_catalog()
    write_xlsx()
    write_pdf()
    write_png()
    write_school_notice()
    (OUT / "lists" / "mensaje_confuso.txt").write_text(
        "hola, lo mismo que la otra vez pero el alfajor subió, el grande, y las gaseosas igual que siempre creo. "
        "después te paso lo de las galletitas\n", encoding="utf-8")
    print("Datos de ejemplo generados en", OUT)
