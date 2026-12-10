# -*- coding: utf-8 -*-
"""
AEROSIGMA Web - gerador de heliponto
====================================
Gera a planta técnica (PDF) e o arquivo KML (Google Earth) de um heliponto.

Organização deste arquivo
    1. Configuração e constantes
    2. Modelos de dados (Parametros, Arquivos)
    3. Utilidades (coordenadas, nomes, altitude)
    4. Geometria do heliponto
    5. Exportação: KML e planta técnica (PDF/PNG)
    6. Serviço de geração
    7. Interface (Streamlit)

Arquivos na mesma pasta:  app.py | capa.png | requirements.txt
"""
import base64
import io
import logging
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import numpy as np
import requests
import streamlit as st
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.figure import Figure
import matplotlib.patches as patches

# Pacotes opcionais: se faltarem, o app continua funcionando sem essa parte.
try:
    from streamlit_geolocation import streamlit_geolocation
except Exception:  # pragma: no cover
    streamlit_geolocation = None
try:
    import folium
    from streamlit_folium import st_folium
except Exception:  # pragma: no cover
    folium = None
    st_folium = None


# ======================================================================
# 1. CONFIGURAÇÃO E CONSTANTES
# ======================================================================
VERSAO = "2.1"
logger = logging.getLogger("aerosigma")

# Aparência (troque True/False para ligar ou desligar)
FUNDO_COM_FOTO = True    # foto da capa como fundo da página (desfocada)
CAPA_NO_TOPO = True      # foto nítida no topo da página

PASTA = Path(__file__).parent
NOMES_CAPA = ["capa.png", "capa.jpg", "capa.jpeg", "capa.webp"]
MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}

# Geodésia
RAIO_TERRA_M = 6_378_137.0
METROS_POR_GRAU = 111_000.0          # aproximação usada nos quadrados da TLOF e do FATO

# Regras do projeto
FATOR_FATO = 1.25                    # FATO = 125% da TLOF
DECLINACAO_MAGNETICA_GRAUS = -21.5   # estimativa (WMM, Brasil); negativa = Oeste
TLOF_MIN_M, TLOF_MAX_M, TLOF_PADRAO_M = 10, 30, 20
TAMANHOS_TLOF_M: List[int] = list(range(TLOF_MIN_M, TLOF_MAX_M + 1))   # 10, 11, 12 ... 30
TLOF_REFERENCIA_DESENHO_M = 20.0     # tamanho para o qual as marcações da planta foram desenhadas

OPCOES_PESO: Dict[str, float] = {
    "3 toneladas (3.000 kg)": 3000.0,
    "5 toneladas (5.000 kg)": 5000.0,
    "8 toneladas (8.000 kg)": 8000.0,
    "12 toneladas (12.000 kg)": 12000.0,
}
PESO_PADRAO_KG = 5000.0

# Cone (superfície) de aproximação
CONE_COMPRIMENTO_M = 1200.0
CONE_INCLINACAO = 8.0                # 8:1 (horizontal : vertical)
CONE_ABERTURA_GRAUS = 15.0
CONE_LARGURA_INICIAL_M = 15.0        # meia-largura na cabeceira
CONE_SECOES = 10

# Referência de altura no KML
REF_SOLO = "solo"
REF_MSL = "msl"
ROTULO_REFERENCIA = {REF_SOLO: "Acima do chão (recomendado)", REF_MSL: "Altitude absoluta (nível do mar)"}

# Posição de exemplo (só para o mapa não começar vazio)
LAT_EXEMPLO, LON_EXEMPLO = -25.378215, -49.214915

Ponto3D = Tuple[float, float, float]


# ======================================================================
# 2. MODELOS DE DADOS
# ======================================================================
@dataclass(frozen=True)
class Parametros:
    """Tudo o que define um heliponto. Valida os dados ao ser criado."""
    lat: float
    lon: float
    tlof_m: float
    peso_kg: float
    rumo_verdadeiro: float
    nome: str
    altitude_m: Optional[float] = None
    altura_solo_m: float = 0.0
    referencia_altura: str = REF_SOLO

    def __post_init__(self) -> None:
        if not -90.0 <= self.lat <= 90.0:
            raise ValueError("a latitude deve estar entre -90 e 90.")
        if not -180.0 <= self.lon <= 180.0:
            raise ValueError("a longitude deve estar entre -180 e 180.")
        if not TLOF_MIN_M <= self.tlof_m <= TLOF_MAX_M:
            raise ValueError(f"o tamanho da TLOF deve estar entre {TLOF_MIN_M} e {TLOF_MAX_M} metros.")
        if self.peso_kg <= 0:
            raise ValueError("o peso máximo deve ser maior que zero.")
        if not 0.0 <= self.rumo_verdadeiro <= 360.0:
            raise ValueError("a direção de aproximação deve estar entre 0 e 360 graus.")
        if self.altura_solo_m < 0:
            raise ValueError("a altura em relação ao chão não pode ser negativa.")
        if self.referencia_altura not in (REF_SOLO, REF_MSL):
            raise ValueError("referência de altura desconhecida.")

    @property
    def rumo_magnetico(self) -> float:
        return round((self.rumo_verdadeiro - DECLINACAO_MAGNETICA_GRAUS) % 360, 1)

    @property
    def lado_fato_m(self) -> float:
        return self.tlof_m * FATOR_FATO

    @property
    def usa_altitude_absoluta(self) -> bool:
        return self.referencia_altura == REF_MSL and self.altitude_m is not None


@dataclass(frozen=True)
class Arquivos:
    """Arquivos gerados (ficam na memória) e informações para mostrar ao usuário."""
    parametros: Parametros
    pdf: bytes
    kml: bytes
    png: bytes
    zip: bytes
    nome_pdf: str
    nome_kml: str
    nome_zip: str
    altitude_origem: str


# ======================================================================
# 3. UTILIDADES
# ======================================================================
def ler_coordenadas(texto: str) -> Optional[Tuple[float, float]]:
    """Lê 'lat, lon' como o Google Maps copia (ex.: -25.378215, -49.214915). Devolve None se não entender."""
    if not texto:
        return None
    t = texto.replace("−", "-").replace("–", "-")
    numeros = re.findall(r"[-+]?\d+(?:[.,]\d+)?", t)
    if len(numeros) < 2:
        return None
    try:
        lat = float(numeros[0].replace(",", "."))
        lon = float(numeros[1].replace(",", "."))
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def nome_direcao(graus: float) -> str:
    pontos = ["Norte", "Nordeste", "Leste", "Sudeste", "Sul", "Sudoeste", "Oeste", "Noroeste"]
    return pontos[int(((graus % 360) + 22.5) // 45) % 8]


def nome_arquivo_seguro(texto: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", (texto or "").strip(), flags=re.UNICODE).strip("_")
    return s or "Heliponto"


def buscar_altitude(lat: float, lon: float) -> Optional[float]:
    """Altitude do terreno em metros. Tenta duas fontes gratuitas; devolve None se nenhuma responder."""
    try:
        r = requests.get("https://api.open-meteo.com/v1/elevation",
                         params={"latitude": f"{lat:.6f}", "longitude": f"{lon:.6f}"}, timeout=4)
        valores = r.json().get("elevation")
        if valores:
            return float(valores[0])
    except Exception as erro:
        logger.warning("Altitude (open-meteo) indisponível: %s", erro)
    try:
        r = requests.get("https://api.open-elevation.com/api/v1/lookup",
                         params={"locations": f"{lat:.6f},{lon:.6f}"}, timeout=4)
        return float(r.json()["results"][0]["elevation"])
    except Exception as erro:
        logger.warning("Altitude (open-elevation) indisponível: %s", erro)
    return None


def resolver_altitude(lat: float, lon: float, automatica: bool,
                      manual: Optional[float]) -> Tuple[Optional[float], str]:
    """Devolve (altitude, origem). A origem é um texto para mostrar ao usuário."""
    if automatica:
        alt = buscar_altitude(lat, lon)
        return (alt, "buscada automaticamente") if alt is not None else (None, "não informada")
    if manual is not None:
        return float(manual), "digitada por você"
    return None, "não informada"


# ======================================================================
# 4. GEOMETRIA
# ======================================================================
def deslocar_ponto(lat: float, lon: float, distancia_m: float, azimute_deg: float) -> Tuple[float, float]:
    """Anda 'distancia_m' metros a partir de (lat, lon) na direção 'azimute_deg' (0 = Norte, 90 = Leste)."""
    lat_rad, lon_rad = math.radians(lat), math.radians(lon)
    azim_rad = math.radians(azimute_deg)
    d_r = distancia_m / RAIO_TERRA_M
    lat2 = math.asin(math.sin(lat_rad) * math.cos(d_r) +
                     math.cos(lat_rad) * math.sin(d_r) * math.cos(azim_rad))
    lon2 = lon_rad + math.atan2(math.sin(azim_rad) * math.sin(d_r) * math.cos(lat_rad),
                                math.cos(d_r) - math.sin(lat_rad) * math.sin(lat2))
    return math.degrees(lat2), math.degrees(lon2)


class Geometria:
    """Pontos 3D (lat, lon, altura) do FATO, da TLOF e do cone de aproximação."""

    def __init__(self, p: Parametros) -> None:
        self.p = p

    # ---- altura e modo de altitude do KML ----
    def _z(self, extra: float = 0.0) -> float:
        base = self.p.altitude_m if self.p.usa_altitude_absoluta else 0.0
        return base + self.p.altura_solo_m + extra

    @property
    def modo_plano(self) -> str:
        if self.p.usa_altitude_absoluta:
            return "absolute"
        return "relativeToGround" if self.p.altura_solo_m > 0 else "clampToGround"

    @property
    def modo_cone(self) -> str:
        return "absolute" if self.p.usa_altitude_absoluta else "relativeToGround"

    # ---- figuras ----
    def _quadrado(self, lado_m: float, extra_z: float) -> List[Ponto3D]:
        meio = lado_m / 2.0
        cos_lat = math.cos(math.radians(self.p.lat))
        pontos = []
        for dx, dy in [(-meio, meio), (meio, meio), (meio, -meio), (-meio, -meio)]:
            pontos.append((self.p.lat + dy / METROS_POR_GRAU,
                           self.p.lon + dx / (METROS_POR_GRAU * cos_lat),
                           self._z(extra_z)))
        pontos.append(pontos[0])
        return pontos

    def fato(self) -> List[Ponto3D]:
        return self._quadrado(self.p.lado_fato_m, 0.0)

    def tlof(self) -> List[Ponto3D]:
        return self._quadrado(self.p.tlof_m, 0.1)

    def cone(self) -> List[List[Ponto3D]]:
        p = self.p
        passo = CONE_COMPRIMENTO_M / CONE_SECOES
        tan_abertura = math.tan(math.radians(CONE_ABERTURA_GRAUS))
        secoes: List[List[Ponto3D]] = []
        for i in range(CONE_SECOES):
            d1, d2 = i * passo, (i + 1) * passo
            z1, z2 = self._z(d1 / CONE_INCLINACAO), self._z(d2 / CONE_INCLINACAO)
            larg1 = CONE_LARGURA_INICIAL_M + d1 * tan_abertura
            larg2 = CONE_LARGURA_INICIAL_M + d2 * tan_abertura
            c1 = deslocar_ponto(p.lat, p.lon, d1, p.rumo_verdadeiro)
            c2 = deslocar_ponto(p.lat, p.lon, d2, p.rumo_verdadeiro)
            e1 = deslocar_ponto(c1[0], c1[1], larg1, p.rumo_verdadeiro - 90)
            d1p = deslocar_ponto(c1[0], c1[1], larg1, p.rumo_verdadeiro + 90)
            e2 = deslocar_ponto(c2[0], c2[1], larg2, p.rumo_verdadeiro - 90)
            d2p = deslocar_ponto(c2[0], c2[1], larg2, p.rumo_verdadeiro + 90)
            secoes.append([(e1[0], e1[1], z1), (d1p[0], d1p[1], z1),
                           (d2p[0], d2p[1], z2), (e2[0], e2[1], z2), (e1[0], e1[1], z1)])
        return secoes


# ======================================================================
# 5. EXPORTAÇÃO: KML E PLANTA TÉCNICA
# ======================================================================
def gerar_kml(p: Parametros, geo: Geometria) -> str:
    """Monta o KML para o Google Earth (centro, FATO, TLOF e as seções do cone)."""
    def coords(pontos: List[Ponto3D]) -> str:
        return "\n".join(f"              {x[1]:.8f},{x[0]:.8f},{x[2]:.2f}" for x in pontos)

    def poligono(titulo: str, estilo: str, pontos: List[Ponto3D], modo: str) -> str:
        tess = "<tessellate>1</tessellate>\n        " if modo == "clampToGround" else ""
        return f"""    <Placemark>
      <name>{titulo}</name>
      <styleUrl>#{estilo}</styleUrl>
      <Polygon>
        {tess}<altitudeMode>{modo}</altitudeMode>
        <outerBoundaryIs>
          <LinearRing>
            <coordinates>
{coords(pontos)}
            </coordinates>
          </LinearRing>
        </outerBoundaryIs>
      </Polygon>
    </Placemark>
"""

    kml = f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <name>{xml_escape(p.nome)}</name>
    <LookAt>
      <longitude>{p.lon:.8f}</longitude>
      <latitude>{p.lat:.8f}</latitude>
      <altitude>0</altitude>
      <heading>{p.rumo_verdadeiro:.1f}</heading>
      <tilt>55</tilt>
      <range>{max(220.0, p.lado_fato_m * 8):.0f}</range>
      <altitudeMode>relativeToGround</altitudeMode>
    </LookAt>
    <Style id="estiloFato">
      <PolyStyle><color>40fc8181</color><fill>1</fill><outline>1</outline></PolyStyle>
      <LineStyle><color>ffe53e3e</color><width>3</width></LineStyle>
    </Style>
    <Style id="estiloTlof">
      <PolyStyle><color>f05d361a</color><fill>1</fill><outline>1</outline></PolyStyle>
      <LineStyle><color>ffffffff</color><width>2</width></LineStyle>
    </Style>
    <Style id="estiloCone">
      <PolyStyle><color>5aff9933</color><fill>1</fill><outline>1</outline></PolyStyle>
      <LineStyle><color>ffff9933</color><width>1</width></LineStyle>
    </Style>
    <Placemark>
      <name>Centro do heliponto</name>
      <description>Latitude {p.lat:.6f}, longitude {p.lon:.6f}</description>
      <Point>
        <altitudeMode>clampToGround</altitudeMode>
        <coordinates>{p.lon:.8f},{p.lat:.8f},0</coordinates>
      </Point>
    </Placemark>
"""
    kml += poligono("Área de Segurança FATO", "estiloFato", geo.fato(), geo.modo_plano)
    kml += poligono("TLOF - Heliponto", "estiloTlof", geo.tlof(), geo.modo_plano)
    for i, secao in enumerate(geo.cone(), start=1):
        kml += poligono(f"Cone de Aproximação - Seção {i}", "estiloCone", secao, geo.modo_cone)
    kml += "  </Document>\n</kml>\n"
    return kml


def _rodar(x: float, y: float, ang_deg: float) -> Tuple[float, float]:
    rad = math.radians(ang_deg)
    c, s = math.cos(rad), math.sin(rad)
    return x * c - y * s, x * s + y * c


def desenhar_planta(p: Parametros) -> Figure:
    """Planta técnica. As marcações (H, triângulo, cotas, setas) são proporcionais ao tamanho da TLOF."""
    k = p.tlof_m / TLOF_REFERENCIA_DESENHO_M          # 1,0 para uma TLOF de 20 m
    ang_centro = 90 - p.rumo_verdadeiro               # rumo (0 = Norte, horário) -> ângulo do gráfico
    rad_rumo = math.radians(ang_centro)

    fig = Figure(figsize=(8.5, 11))
    ax = fig.subplots()
    ax.set_aspect("equal")
    ax.set_xlim(-65, 65)
    ax.set_ylim(-65, 65)

    # Fundo em degradê e faixas da direção de aproximação
    raios = np.linspace(60, 15, 10)
    for idx, r in enumerate(raios):
        ax.add_patch(patches.Circle((0, 0), r, color="#2B6CB0", alpha=0.08 + (len(raios) - idx) * 0.025, linewidth=0))
    for i in range(6, 0, -1):
        ax.add_patch(patches.Wedge((0, 0), i * 9.0, ang_centro - 12, ang_centro + 12,
                                   facecolor="#3182CE", alpha=0.06 + i * 0.03, edgecolor=None))

    # FATO e TLOF
    lado_fato = p.lado_fato_m
    ax.add_patch(patches.Rectangle((-lado_fato / 2, -lado_fato / 2), lado_fato, lado_fato, linewidth=2,
                                   edgecolor="#E53E3E", facecolor="#FED7D7", alpha=0.6, linestyle="--",
                                   label="FATO de Segurança"))
    ax.add_patch(patches.Rectangle((-p.tlof_m / 2, -p.tlof_m / 2), p.tlof_m, p.tlof_m, linewidth=2.5,
                                   edgecolor="white", facecolor="#1A365D", alpha=0.98,
                                   label=f"TLOF Principal ({p.tlof_m:g}m)"))

    # Triângulo tracejado orientador (rumo magnético)
    r_tri = 5.0 * k
    base = [(r_tri * math.cos(j * 2 * math.pi / 3 + math.pi / 2), r_tri * math.sin(j * 2 * math.pi / 3 + math.pi / 2))
            for j in range(3)]
    base.append(base[0])
    tri = [_rodar(x, y, p.rumo_magnetico) for x, y in base]
    for j in range(3):
        ax.plot([tri[j][0], tri[j + 1][0]], [tri[j][1], tri[j + 1][1]],
                color="white", linewidth=2.0, linestyle=(0, (5, 5)))

    # Letra H tracejada (rumo magnético)
    hw, hh = 1.8 * k, 3.0 * k
    for p1, p2 in [((-hw / 2, -hh / 2), (-hw / 2, hh / 2)),
                   ((hw / 2, -hh / 2), (hw / 2, hh / 2)),
                   ((-hw / 2, 0), (hw / 2, 0))]:
        x1, y1 = _rodar(p1[0], p1[1], p.rumo_magnetico)
        x2, y2 = _rodar(p2[0], p2[1], p.rumo_magnetico)
        passos = 6
        for n in range(passos):
            t1, t2 = n / passos, min(1.0, (n + 0.6) / passos)
            ax.plot([x1 + (x2 - x1) * t1, x1 + (x2 - x1) * t2],
                    [y1 + (y2 - y1) * t1, y1 + (y2 - y1) * t2], color="white", linewidth=2.0)

    # Peso máximo e cota de tamanho (rotacionados 180°)
    ax.text(-5.0 * k, -3.5 * k, f"{p.peso_kg / 1000:.1f}t", color="white", fontsize=max(4.5, 6.0 * min(k, 1.0)),
            fontweight="bold", ha="center", va="center", rotation=180,
            bbox=dict(boxstyle="square,pad=0.15", facecolor="#2B6CB0", edgecolor="white"))
    ax.text(p.tlof_m / 2 - 4.5 * k, p.tlof_m / 2 - 2.0 * k, f"{int(p.tlof_m)} m", color="white",
            fontsize=max(6.0, 9.0 * min(k, 1.0)), fontweight="bold", ha="center", va="center", rotation=180,
            bbox=dict(boxstyle="square,pad=0.2", facecolor="#1A365D", edgecolor="white"))

    # Duas setas no canto superior esquerdo da TLOF
    seta = dict(arrowstyle="->", color="white", lw=2.5)
    ax.annotate("", xy=(-3.0 * k, 5.0 * k), xytext=(-3.0 * k, 8.0 * k), arrowprops=seta)
    ax.annotate("", xy=(-6.5 * k, 5.0 * k), xytext=(-6.5 * k, 2.0 * k), arrowprops=seta)

    # Biruta no canto inferior esquerdo do FATO (sempre fora da TLOF, qualquer que seja o tamanho)
    bx = by = -lado_fato / 2
    ax.plot([bx, bx], [by, by + 3.0], color="black", linewidth=1.5)
    ax.add_patch(patches.Polygon([[bx, by + 3.0], [bx + 3.0, by + 2.2], [bx + 3.0, by + 0.8]], color="#DD6B20"))
    # Rótulo: acima do mastro (posição original). Em TLOF pequena (< 20 m) vai abaixo, fora do FATO,
    # para não cobrir a área de pouso.
    rotulo_y = by + 4.0 if k >= 1 else by - 3.0
    ax.text(bx + 1.5, rotulo_y, "BIRUTA", fontsize=5, fontweight="bold", color="white", ha="center",
            bbox=dict(boxstyle="square,pad=0.15", facecolor="#1A365D", edgecolor="white"))

    # Eixo de aproximação, título, legenda e quadro de especificações
    ax.plot([0, 52 * math.cos(rad_rumo)], [0, 52 * math.sin(rad_rumo)], color="#2B6CB0", linestyle="-",
            linewidth=3, label=f"Eixo Aprox: {p.rumo_verdadeiro:g}°V / {p.rumo_magnetico}°M")
    ax.set_title(f"AEROSIGMA - PLANTA TÉCNICA DE HELIPONTO\nProjeto: {p.nome}", fontsize=12, fontweight="bold", pad=20)
    ax.legend(loc="lower left", fontsize=8)
    ax.grid(True, linestyle=":", alpha=0.6)

    alt_txt = f"{p.altitude_m:.1f} m (MSL)" if p.altitude_m is not None else "não informada"
    fig.text(0.12, 0.08,
             f" ESPECIFICAÇÕES TÉCNICAS DA INFRAESTRUTURA:\n"
             f" -------------------------------------------------------------------\n"
             f" Coordenadas do Centro : Lat {p.lat:.6f}° | Lon {p.lon:.6f}°\n"
             f" Altitude de Referência  : {alt_txt}\n"
             f" Peso Máx. da Aeronave (MTOW): {p.peso_kg:,.1f} kg\n"
             f" Dimensão do Heliponto (TLOF): {p.tlof_m:g} metros\n"
             f" Declinação Magnética  : {DECLINACAO_MAGNETICA_GRAUS}° W\n"
             f" Orientação Rumo       : {p.rumo_verdadeiro:g}° (Verdadeiro) -> {p.rumo_magnetico}° (Magnético)\n"
             f" Norma Reguladora      : RBAC 154 / ICA 63-19\n",
             fontsize=9, bbox=dict(boxstyle="round,pad=0.5", facecolor="#EDF2F7", edgecolor="#CBD5E0"))
    fig.tight_layout()
    fig.subplots_adjust(bottom=0.31)
    return fig


def figura_para_pdf(fig: Figure) -> bytes:
    buf = io.BytesIO()
    with PdfPages(buf) as pdf:
        pdf.savefig(fig)
    return buf.getvalue()


def figura_para_png(fig: Figure, dpi: int = 110) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=dpi)
    return buf.getvalue()


# ======================================================================
# 6. SERVIÇO DE GERAÇÃO
# ======================================================================
def gerar_arquivos(p: Parametros, altitude_origem: str = "não informada") -> Arquivos:
    """Gera PDF, KML, PNG de pré-visualização e ZIP, tudo na memória (nada é gravado em disco)."""
    geo = Geometria(p)
    kml = gerar_kml(p, geo).encode("utf-8")
    fig = desenhar_planta(p)
    pdf, png = figura_para_pdf(fig), figura_para_png(fig)

    base = nome_arquivo_seguro(p.nome)
    nome_pdf, nome_kml, nome_zip = f"Planta_Tecnica_{base}.pdf", f"{base}.kml", f"{base}_completo.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(nome_pdf, pdf)
        z.writestr(nome_kml, kml)
    return Arquivos(parametros=p, pdf=pdf, kml=kml, png=png, zip=buf.getvalue(),
                    nome_pdf=nome_pdf, nome_kml=nome_kml, nome_zip=nome_zip, altitude_origem=altitude_origem)


# ======================================================================
# 7. INTERFACE (STREAMLIT)
# ======================================================================
def reiniciar() -> None:
    (getattr(st, "rerun", None) or st.experimental_rerun)()


def iniciar_estado() -> None:
    padroes = {
        "lat": LAT_EXEMPLO, "lon": LON_EXEMPLO, "w_lat": LAT_EXEMPLO, "w_lon": LON_EXEMPLO,
        "w_alt": 0.0, "posicao_definida": False, "origem_posicao": "", "ultimo_gps": None,
        "precisao_gps": None, "ultimo_clique": None, "resultado": None,
    }
    for chave, valor in padroes.items():
        st.session_state.setdefault(chave, valor)


def definir_posicao(lat: float, lon: float, origem: str = "") -> None:
    """Pede para trocar a posição. É aplicada no início da próxima execução (antes de criar os campos)."""
    st.session_state["_pendente"] = {"lat": float(lat), "lon": float(lon), "origem": origem}


def aplicar_pendencia() -> None:
    p = st.session_state.pop("_pendente", None)
    if p:
        st.session_state.lat = st.session_state.w_lat = p["lat"]
        st.session_state.lon = st.session_state.w_lon = p["lon"]
        st.session_state.posicao_definida = True
        st.session_state.origem_posicao = p["origem"]


def mover(azimute: float) -> None:
    """Ajuste fino: anda alguns metros na direção escolhida."""
    passo = float(st.session_state.get("passo_ajuste", 1))
    lat, lon = deslocar_ponto(st.session_state.lat, st.session_state.lon, passo, azimute)
    definir_posicao(lat, lon, "ajuste fino")


def mostrar_imagem(img, **kw) -> None:
    try:
        st.image(img, use_container_width=True, **kw)
    except TypeError:
        st.image(img, use_column_width=True, **kw)


# ---------------------------------------------------------------- capa e fundo
def achar_capa() -> Optional[Path]:
    for nome in NOMES_CAPA:
        p = PASTA / nome
        if p.exists():
            return p
    return None


_cache = getattr(st, "cache_data", None) or (lambda **kw: (lambda f: f))


@_cache(show_spinner=False)
def fundo_base64(caminho: str, assinatura_arquivo: tuple) -> Tuple[str, str]:
    """Foto desfocada e escurecida, em JPEG leve, para usar de fundo. Se der erro, usa a foto original."""
    try:
        from PIL import Image, ImageEnhance, ImageFilter
        img = Image.open(caminho).convert("RGB")
        escala = 1400.0 / max(img.size)
        img = img.resize((max(1, int(img.width * escala)), max(1, int(img.height * escala))), Image.LANCZOS)
        img = img.filter(ImageFilter.GaussianBlur(radius=10))
        img = ImageEnhance.Brightness(img).enhance(0.55)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=72)
        return base64.b64encode(buf.getvalue()).decode(), "image/jpeg"
    except Exception:
        p = Path(caminho)
        return base64.b64encode(p.read_bytes()).decode(), MIMES.get(p.suffix.lower(), "image/png")


def css_fundo(b64: str, mime: str) -> str:
    return f"""<style>
.stApp {{ background-image: url("data:{mime};base64,{b64}") !important; background-size: cover !important;
         background-position: center !important; background-attachment: fixed !important; }}
[data-testid="stHeader"] {{ background: transparent !important; }}
.block-container {{ background: rgba(255,255,255,0.90); border-radius: 18px;
                   padding: 2rem 1.5rem 3rem 1.5rem !important; margin-top: 1rem; margin-bottom: 1rem; }}
@media (prefers-color-scheme: dark) {{ .block-container {{ background: rgba(14,17,23,0.88); }} }}
</style>"""


def aplicar_fundo() -> None:
    p = achar_capa()
    if FUNDO_COM_FOTO and p:
        b64, mime = fundo_base64(str(p), (p.stat().st_mtime_ns, p.stat().st_size))
        st.markdown(css_fundo(b64, mime), unsafe_allow_html=True)


def mostrar_capa() -> None:
    p = achar_capa() if CAPA_NO_TOPO else None
    if not p:
        return
    b64 = base64.b64encode(p.read_bytes()).decode()
    st.markdown(
        f'<div style="text-align:center;margin-bottom:14px">'
        f'<img src="data:{MIMES[p.suffix.lower()]};base64,{b64}" '
        f'style="width:100%;max-width:440px;border-radius:14px;box-shadow:0 4px 14px rgba(0,0,0,.25)"></div>',
        unsafe_allow_html=True)


# ---------------------------------------------------------------- mapa
def mapa_confirmacao(lat: float, lon: float, tlof: float, rumo: float):
    """Mapa de satélite com o heliponto no tamanho real, para conferir se caiu no lugar certo."""
    geo = Geometria(Parametros(lat=lat, lon=lon, tlof_m=tlof, peso_kg=PESO_PADRAO_KG,
                               rumo_verdadeiro=rumo, nome="Pré-visualização"))
    m = folium.Map(location=[lat, lon], zoom_start=20 if tlof <= 20 else 19, max_zoom=21, tiles=None,
                   control_scale=True)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Imagens: Esri, Maxar, Earthstar Geographics", name="Satélite", max_zoom=21, max_native_zoom=19,
    ).add_to(m)
    folium.Polygon([(x[0], x[1]) for x in geo.fato()], color="#E53E3E", weight=2, dash_array="6", fill=True,
                   fill_opacity=0.15, tooltip="Área de segurança (FATO)").add_to(m)
    folium.Polygon([(x[0], x[1]) for x in geo.tlof()], color="white", weight=2, fill=True,
                   fill_color="#1A365D", fill_opacity=0.75, tooltip="Área de pouso (TLOF)").add_to(m)
    folium.PolyLine([(lat, lon), deslocar_ponto(lat, lon, 60, rumo)], color="#63B3ED", weight=4,
                    tooltip="Direção de aproximação").add_to(m)
    folium.Marker([lat, lon], tooltip="Centro do heliponto").add_to(m)
    return m


def chamar_st_folium(m, chave: str):
    try:
        return st_folium(m, height=420, use_container_width=True, returned_objects=["last_clicked"], key=chave)
    except TypeError:
        return st_folium(m, height=420, width=700, returned_objects=["last_clicked"], key=chave)


# ---------------------------------------------------------------- seções da página
def secao_introducao() -> None:
    st.title("🚁 AEROSIGMA")
    st.subheader("Gerador de Heliponto")
    st.write("Em poucos passos você recebe a **planta técnica (PDF)** e o **arquivo para o Google Earth (KML)** "
             "do seu heliponto.")
    with st.expander("ℹ️ Como usar (leva 1 minuto)"):
        st.markdown(
            "1. **Informe onde fica o heliponto** (GPS, Google Maps ou digitando).\n"
            "2. **Escolha o tamanho e o peso** do helicóptero.\n"
            "3. **Escolha a direção** de aproximação.\n"
            "4. **Confira no mapa** se o desenho caiu no lugar certo e ajuste se precisar.\n"
            "5. Toque em **Gerar** e depois **baixe os arquivos**. Você pode baixar o PDF e o Google Earth "
            "quantas vezes quiser, sem gerar de novo.")
    with st.expander("📖 O que significam TLOF, FATO e MTOW?"):
        st.markdown(
            "- **TLOF**: a área de pouso e decolagem, onde o helicóptero toca o chão.\n"
            f"- **FATO**: a área de segurança em volta da TLOF (aqui, {round((FATOR_FATO - 1) * 100)}% maior que a TLOF).\n"
            "- **MTOW**: o peso máximo de decolagem do helicóptero, escrito no manual dele.\n"
            "- **Direção de aproximação**: de que lado fica o corredor livre de obstáculos para o helicóptero "
            "chegar e sair. 0° é Norte, 90° é Leste, 180° é Sul e 270° é Oeste.")


def secao_local() -> Tuple[float, float]:
    st.header("1️⃣ Onde fica o heliponto?")
    aba_gps, aba_colar, aba_digitar = st.tabs(["📍 GPS do celular", "📋 Colar do Google Maps", "✍️ Digitar"])

    with aba_gps:
        if streamlit_geolocation is None:
            st.info("O GPS não está disponível nesta instalação. Use a aba **Colar do Google Maps** ou **Digitar**.")
        else:
            st.write("Fique **no centro do heliponto**, de preferência ao ar livre, toque no ícone abaixo e "
                     "permita o acesso à localização.")
            loc = streamlit_geolocation()
            if loc and loc.get("latitude") and loc.get("longitude"):
                chave = (round(float(loc["latitude"]), 7), round(float(loc["longitude"]), 7))
                if st.session_state.ultimo_gps != chave:
                    st.session_state.ultimo_gps = chave
                    st.session_state.precisao_gps = loc.get("accuracy")
                    definir_posicao(chave[0], chave[1], "GPS")
                    reiniciar()
            prec = st.session_state.precisao_gps
            if st.session_state.origem_posicao == "GPS" and prec:
                if prec <= 10:
                    st.success(f"GPS aplicado. Margem de erro: cerca de {prec:.0f} m.")
                else:
                    st.warning(f"GPS aplicado, mas com margem de erro de cerca de {prec:.0f} m. "
                               "Confira no mapa (passo 4) e ajuste o ponto.")
            st.caption("O GPS do celular costuma errar de 5 a 30 metros, principalmente em cima de prédios ou "
                       "entre construções. Por isso, confira sempre o resultado no mapa.")

    with aba_colar:
        st.write("No **Google Maps**, toque e segure no centro do heliponto até aparecer um alfinete vermelho. "
                 "Os números aparecem na tela: toque neles para copiar e cole abaixo.")
        txt = st.text_input("Coordenadas (exemplo: -25.378215, -49.214915)", key="txt_coord")
        if st.button("Usar estas coordenadas", key="btn_colar"):
            lido = ler_coordenadas(txt)
            if lido is None:
                st.error("Não consegui entender. Cole os dois números como o Google Maps mostra, "
                         "por exemplo: -25.378215, -49.214915")
            else:
                definir_posicao(lido[0], lido[1], "Google Maps")
                reiniciar()

    with aba_digitar:
        st.number_input("Latitude", key="w_lat", format="%.6f", step=0.00001, min_value=-90.0, max_value=90.0)
        st.number_input("Longitude", key="w_lon", format="%.6f", step=0.00001, min_value=-180.0, max_value=180.0)

    lat, lon = float(st.session_state.w_lat), float(st.session_state.w_lon)
    st.session_state.lat, st.session_state.lon = lat, lon
    definida = (st.session_state.posicao_definida or abs(lat - LAT_EXEMPLO) > 1e-7 or abs(lon - LON_EXEMPLO) > 1e-7)
    if definida:
        origem = f" (via {st.session_state.origem_posicao})" if st.session_state.origem_posicao else ""
        st.success(f"📌 Local escolhido: **{lat:.6f}, {lon:.6f}**{origem}")
    else:
        st.warning("⚠️ Esta é só uma posição de exemplo (Curitiba). Escolha uma das 3 opções acima "
                   "para informar o local real do heliponto.")
    return lat, lon


def secao_tamanho_peso() -> Tuple[float, float, float]:
    st.header("2️⃣ Tamanho e peso")
    rotulo_peso = st.selectbox("Peso máximo do helicóptero (MTOW)", list(OPCOES_PESO), index=1, key="peso_rotulo",
                               help="Está no manual do helicóptero. Na dúvida, use o maior que vai pousar aqui.")
    tlof = float(st.selectbox("Tamanho da área de pouso (TLOF)", TAMANHOS_TLOF_M,
                              index=TAMANHOS_TLOF_M.index(TLOF_PADRAO_M), key="tlof_m",
                              format_func=lambda n: f"{n} metros",
                              help=f"Lado do quadrado onde o helicóptero pousa ({TLOF_MIN_M} a {TLOF_MAX_M} metros)."))
    onde = st.radio("O heliponto fica...", ["No chão (térreo)", "Em cima de uma construção (laje, prédio)"], key="onde")
    altura_solo = 0.0
    if onde.startswith("Em cima"):
        altura_solo = float(st.number_input("Altura do piso do heliponto em relação ao chão (metros)",
                                            min_value=0.0, max_value=500.0, value=10.0, step=0.5, key="w_altura"))
    return tlof, OPCOES_PESO[rotulo_peso], altura_solo


def secao_direcao(lat: float, lon: float) -> float:
    st.header("3️⃣ Direção de aproximação")
    rumo = float(st.slider("Direção (em graus)", 0, 359, 140, key="rumo_aprox",
                           help="0° = Norte, 90° = Leste, 180° = Sul, 270° = Oeste."))
    rumo_mag = Parametros(lat=lat, lon=lon, tlof_m=TLOF_PADRAO_M, peso_kg=PESO_PADRAO_KG,
                          rumo_verdadeiro=rumo, nome="-").rumo_magnetico
    st.caption(f"Direção escolhida: **{rumo:.0f}° ({nome_direcao(rumo)})** — equivale a {rumo_mag}° no rumo magnético.")
    return rumo


def secao_mapa(lat: float, lon: float, tlof: float, rumo: float) -> None:
    st.header("4️⃣ Confira no mapa")
    url_maps = (f"https://www.google.com/maps/@?api=1&map_action=map&center={lat:.6f},{lon:.6f}"
                f"&zoom=20&basemap=satellite")
    st.markdown(f"🛰️ [Abrir este ponto no Google Maps (satélite)]({url_maps})")
    if folium is not None and st_folium is not None:
        st.caption("O quadrado branco é a área de pouso e o tracejado vermelho é a área de segurança, no tamanho real. "
                   "**Toque no mapa** para mover o centro do heliponto para o lugar certo.")
        dados = chamar_st_folium(mapa_confirmacao(lat, lon, tlof, rumo), f"mapa_{lat:.6f}_{lon:.6f}_{int(tlof)}")
        clique = (dados or {}).get("last_clicked")
        if clique and clique.get("lat") is not None and clique.get("lng") is not None:
            novo = (round(clique["lat"], 7), round(clique["lng"], 7))
            if novo != st.session_state.ultimo_clique:
                st.session_state.ultimo_clique = novo
                definir_posicao(novo[0], novo[1], "toque no mapa")
                reiniciar()
    else:
        try:
            import pandas as pd
            st.map(pd.DataFrame({"lat": [lat], "lon": [lon]}), zoom=18)
        except Exception:
            pass
        st.info("Para ver o satélite com o desenho do heliponto aqui dentro, adicione `folium` e `streamlit-folium` "
                "ao requirements.txt. Enquanto isso, use o link acima.")

    st.markdown("**Ajuste fino** — o ponto não está exatamente no centro? Mova:")
    st.select_slider("Quantos metros por toque", options=[0.5, 1, 2, 5, 10], value=1, key="passo_ajuste")
    colunas = st.columns(4)
    for col, rotulo, azimute, chave in zip(colunas, ["⬆️ Norte", "⬇️ Sul", "⬅️ Oeste", "➡️ Leste"],
                                           [0, 180, 270, 90], ["mv_n", "mv_s", "mv_o", "mv_l"]):
        col.button(rotulo, on_click=mover, args=(azimute,), use_container_width=True, key=chave)

    with st.expander("❓ O heliponto saiu no lugar errado (por exemplo, na rua)?"):
        st.markdown(
            "- O **GPS do celular** erra de 5 a 30 metros, principalmente em cima de prédios. "
            "Use o mapa acima e **toque no centro certo** do heliponto.\n"
            "- Ou use a aba **Colar do Google Maps**: segure o dedo no centro do heliponto no Google Maps e cole os números.\n"
            "- Se o heliponto fica **em cima de uma construção**, marque isso no passo 2 e informe a altura. "
            "Assim o desenho aparece na altura certa no Google Earth.")


def secao_gerar(lat: float, lon: float, tlof: float, peso: float, rumo: float, altura_solo: float) -> tuple:
    """Opções avançadas + botão de gerar. Devolve a 'assinatura' das configurações atuais."""
    st.header("5️⃣ Gerar os arquivos")
    with st.expander("⚙️ Opções avançadas (normalmente não precisa mexer)"):
        nome_proj = st.text_input("Nome do projeto", value="", key="nome_projeto",
                                  placeholder=f"Heliponto {tlof:g}m - {peso / 1000:g}t")
        auto_alt = st.checkbox("Buscar a altitude do terreno automaticamente", value=True, key="auto_alt")
        alt_manual = None
        if not auto_alt:
            alt_manual = float(st.number_input("Altitude do terreno (metros acima do nível do mar)",
                                               key="w_alt", format="%.1f", step=1.0))
        referencia = st.selectbox("Como medir a altura no Google Earth", [REF_SOLO, REF_MSL], key="ref_altura",
                                  format_func=ROTULO_REFERENCIA.get,
                                  help="'Acima do chão' acompanha o terreno do Google Earth e evita o desenho flutuando "
                                       "ou afundado. Use 'absoluta' só se o projeto exigir altitude em relação ao nível do mar.")
    nome_final = (nome_proj or "").strip() or f"Heliponto {tlof:g}m - {peso / 1000:g}t"
    assinatura = (round(lat, 6), round(lon, 6), tlof, peso, rumo, altura_solo, referencia, nome_final,
                  auto_alt, alt_manual)

    if st.button("🚀 Gerar planta e arquivo do Google Earth", type="primary", use_container_width=True, key="btn_gerar"):
        try:
            with st.spinner("Gerando os arquivos..."):
                altitude, origem = resolver_altitude(lat, lon, auto_alt, alt_manual)
                params = Parametros(lat=lat, lon=lon, tlof_m=tlof, peso_kg=peso, rumo_verdadeiro=rumo,
                                    nome=nome_final, altitude_m=altitude, altura_solo_m=altura_solo,
                                    referencia_altura=referencia)
                arquivos = gerar_arquivos(params, origem)
        except ValueError as erro:
            st.error(f"Confira os dados: {erro}")
        except Exception:
            logger.exception("Falha ao gerar os arquivos")
            st.error("Não foi possível gerar os arquivos agora. Tente de novo; se continuar, avise a Aerosigma.")
        else:
            st.session_state.resultado = {"arquivos": arquivos, "assinatura": assinatura, "auto_alt": auto_alt}
    return assinatura


def secao_download(assinatura: tuple) -> None:
    res = st.session_state.resultado
    if not res:
        return
    arq: Arquivos = res["arquivos"]
    p = arq.parametros
    st.header("6️⃣ Baixe seus arquivos")
    if res["assinatura"] != assinatura:
        st.warning("Você mudou alguma configuração depois de gerar. Os arquivos abaixo são da versão anterior: "
                   "toque em **Gerar** de novo para atualizar.")
    else:
        st.success("✅ Pronto! Baixe os arquivos abaixo. Você pode baixar quantas vezes quiser.")
    mostrar_imagem(arq.png, caption="Pré-visualização da planta")
    st.download_button("📄 Baixar a planta (PDF)", arq.pdf, file_name=arq.nome_pdf, mime="application/pdf",
                       key="dl_pdf", use_container_width=True)
    st.download_button("🌍 Baixar para o Google Earth (KML)", arq.kml, file_name=arq.nome_kml,
                       mime="application/vnd.google-earth.kml+xml", key="dl_kml", use_container_width=True)
    st.download_button("📦 Baixar tudo de uma vez (ZIP)", arq.zip, file_name=arq.nome_zip, mime="application/zip",
                       key="dl_zip", use_container_width=True)

    alt_txt = f"{p.altitude_m:.1f} m ({arq.altitude_origem})" if p.altitude_m is not None else "não informada"
    modo = "absoluta (nível do mar)" if p.usa_altitude_absoluta else "acima do chão"
    st.caption(f"Projeto: {p.nome} • Local: {p.lat:.6f}, {p.lon:.6f} • TLOF {p.tlof_m:g} m • {p.peso_kg / 1000:g} t • "
               f"Aproximação {p.rumo_verdadeiro:.0f}° ({p.rumo_magnetico}° magnético) • Altura no Google Earth: {modo}"
               + (f", piso a {p.altura_solo_m:g} m do chão" if p.altura_solo_m > 0 else "")
               + f" • Altitude do terreno: {alt_txt}")
    if p.altitude_m is None and res.get("auto_alt"):
        st.info("Não consegui buscar a altitude do terreno (sem internet?). A planta mostra 'não informada'. "
                "Se precisar dela, desmarque a busca automática em Opções avançadas e digite o valor.")
    with st.expander("🌍 Como abrir no Google Earth?"):
        st.markdown(
            "- **No computador:** acesse earth.google.com, abra o menu ☰, vá em **Projetos** e importe o arquivo KML.\n"
            "- **No celular:** toque no arquivo baixado e escolha **Abrir com Google Earth**.\n"
            "- O Google Earth já abre aproximado no heliponto.")


def main() -> None:
    st.set_page_config(page_title="Aerosigma - Helipontos", page_icon="🚁", layout="centered",
                       initial_sidebar_state="collapsed")
    iniciar_estado()
    aplicar_pendencia()
    aplicar_fundo()
    mostrar_capa()

    secao_introducao()
    lat, lon = secao_local()
    tlof, peso, altura_solo = secao_tamanho_peso()
    rumo = secao_direcao(lat, lon)
    secao_mapa(lat, lon, tlof, rumo)
    assinatura = secao_gerar(lat, lon, tlof, peso, rumo, altura_solo)
    secao_download(assinatura)
    st.divider()
    st.caption(f"AEROSIGMA Web • versão {VERSAO}")


if __name__ == "__main__":
    main()
