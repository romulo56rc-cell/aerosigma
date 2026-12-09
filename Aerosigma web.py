# -*- coding: utf-8 -*-
"""
AEROSIGMA Web - gerador de heliponto.
Gera a planta técnica (PDF) e o arquivo KML para o Google Earth, em poucos passos.

Arquivos desta pasta:
  app.py            -> este programa
  capa.png          -> foto da capa da página (troque o arquivo para mudar a foto)
  requirements.txt  -> pacotes necessários
"""
import base64
import io
import math
import re
import zipfile
from pathlib import Path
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
except Exception:
    streamlit_geolocation = None
try:
    import folium
    from streamlit_folium import st_folium
except Exception:
    folium = None
    st_folium = None

PASTA = Path(__file__).parent
NOMES_CAPA = ["capa.png", "capa.jpg", "capa.jpeg", "capa.webp"]

# Aparência (troque True/False para ligar ou desligar)
FUNDO_COM_FOTO = True   # usa a foto da capa como fundo da página (desfocada, para o texto continuar legível)
CAPA_NO_TOPO = True     # mostra a foto também nítida, no topo da página

# Posição de exemplo (só para o mapa não começar vazio)
LAT_EXEMPLO, LON_EXEMPLO = -25.378215, -49.214915

OPCOES_PESO = {
    "3 toneladas (3.000 kg)": 3000.0,
    "5 toneladas (5.000 kg)": 5000.0,
    "8 toneladas (8.000 kg)": 8000.0,
    "12 toneladas (12.000 kg)": 12000.0,
}
OPCOES_TAMANHO = {
    "15 metros (15 m)": 15.0,
    "20 metros (20 m)": 20.0,
    "25 metros (25 m)": 25.0,
    "30 metros (30 m)": 30.0,
}
REF_SOLO = "Acima do chão (recomendado)"
REF_MSL = "Altitude absoluta (nível do mar)"


# ======================================================================
# Funções auxiliares (não dependem da tela)
# ======================================================================
def deslocar_ponto(lat, lon, distancia_m, azimute_deg, raio_terra=6378137.0):
    """Anda 'distancia_m' metros a partir de (lat, lon) na direção 'azimute_deg' (0 = Norte, 90 = Leste)."""
    lat_rad = math.radians(lat)
    lon_rad = math.radians(lon)
    azim_rad = math.radians(azimute_deg)
    d_r = distancia_m / raio_terra
    lat2_rad = math.asin(
        math.sin(lat_rad) * math.cos(d_r) +
        math.cos(lat_rad) * math.sin(d_r) * math.cos(azim_rad)
    )
    lon2_rad = lon_rad + math.atan2(
        math.sin(azim_rad) * math.sin(d_r) * math.cos(lat_rad),
        math.cos(d_r) - math.sin(lat_rad) * math.sin(lat2_rad)
    )
    return math.degrees(lat2_rad), math.degrees(lon2_rad)


def ler_coordenadas(texto):
    """Lê 'lat, lon' como o Google Maps copia (ex.: -25.378215, -49.214915). Devolve (lat, lon) ou None."""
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


def nome_direcao(graus):
    pontos = ["Norte", "Nordeste", "Leste", "Sudeste", "Sul", "Sudoeste", "Oeste", "Noroeste"]
    return pontos[int(((graus % 360) + 22.5) // 45) % 8]


def nome_arquivo_seguro(txt):
    s = re.sub(r"[^\w\-]+", "_", (txt or "").strip(), flags=re.UNICODE).strip("_")
    return s or "Heliponto"


def buscar_altitude(lat, lon):
    """Altitude do terreno (m). Tenta duas fontes gratuitas; devolve None se não conseguir."""
    try:
        r = requests.get("https://api.open-meteo.com/v1/elevation",
                         params={"latitude": f"{lat:.6f}", "longitude": f"{lon:.6f}"}, timeout=4)
        v = r.json().get("elevation")
        if v:
            return float(v[0])
    except Exception:
        pass
    try:
        r = requests.get("https://api.open-elevation.com/api/v1/lookup",
                         params={"locations": f"{lat:.6f},{lon:.6f}"}, timeout=4)
        return float(r.json()["results"][0]["elevation"])
    except Exception:
        return None


# ======================================================================
# Motor: geometria, KML e planta em PDF
# ======================================================================
class AerosigmaEngine:
    R = 6378137.0

    def __init__(self, lat, lon, alt_m, nome_projeto="Heliponto Aerosigma", peso_kg=5000,
                 altura_solo_m=0.0, referencia_altura="solo"):
        self.lat = lat
        self.lon = lon
        self.alt_m = alt_m                    # altitude do terreno em metros (pode ser None)
        self.nome_projeto = nome_projeto
        self.peso_kg = peso_kg
        self.altura_solo_m = altura_solo_m    # altura do piso do heliponto em relação ao chão
        self.referencia_altura = referencia_altura   # "solo" (relativo ao chão) ou "msl" (absoluta)

    # ---------- direção magnética ----------
    def calcular_declinacao_magnetica(self):
        return -21.5  # estimativa WMM Brasil

    def converter_rumo_verdadeiro_para_magnetico(self, rumo_verdadeiro):
        decl = self.calcular_declinacao_magnetica()
        return round((rumo_verdadeiro - decl) % 360, 1)

    def deslocar_ponto(self, lat, lon, distancia_m, azimute_deg):
        return deslocar_ponto(lat, lon, distancia_m, azimute_deg, self.R)

    # ---------- altura para o KML ----------
    def _z(self, extra=0.0):
        base = self.alt_m if (self.referencia_altura == "msl" and self.alt_m is not None) else 0.0
        return base + self.altura_solo_m + extra

    def _modo_plano(self):
        if self.referencia_altura == "msl" and self.alt_m is not None:
            return "absolute"
        return "relativeToGround" if self.altura_solo_m > 0 else "clampToGround"

    def _modo_cone(self):
        return "absolute" if (self.referencia_altura == "msl" and self.alt_m is not None) else "relativeToGround"

    # ---------- geometria ----------
    def _quadrado(self, lado_m, extra_z):
        meio = lado_m / 2.0
        pontos = []
        for dx, dy in [(-meio, meio), (meio, meio), (meio, -meio), (-meio, -meio)]:
            p_lat = self.lat + (dy / 111000.0)
            p_lon = self.lon + (dx / (111000.0 * math.cos(math.radians(self.lat))))
            pontos.append((p_lat, p_lon, self._z(extra_z)))
        pontos.append(pontos[0])
        return pontos

    def gerar_fato_tlof_personalizada(self, tamanho_tlof_m):
        return self._quadrado(tamanho_tlof_m * 1.25, 0.0)

    def gerar_geometria_tlof_e_marcas(self, tamanho_tlof_m):
        return self._quadrado(tamanho_tlof_m, 0.1)

    def gerar_cone_aproximacao_3d(self, azimute_rampa_deg, comprimento_m=1200, inclinacao_rampa=8.0, abertura_deg=15):
        passos = 10
        delta_dist = comprimento_m / passos
        poligonos_cone = []
        for i in range(passos):
            d1 = i * delta_dist
            d2 = (i + 1) * delta_dist
            alt1 = self._z(d1 / inclinacao_rampa)
            alt2 = self._z(d2 / inclinacao_rampa)
            largura1 = 15.0 + (d1 * math.tan(math.radians(abertura_deg)))
            largura2 = 15.0 + (d2 * math.tan(math.radians(abertura_deg)))

            c1_lat, c1_lon = self.deslocar_ponto(self.lat, self.lon, d1, azimute_rampa_deg)
            c2_lat, c2_lon = self.deslocar_ponto(self.lat, self.lon, d2, azimute_rampa_deg)
            e1_lat, e1_lon = self.deslocar_ponto(c1_lat, c1_lon, largura1, azimute_rampa_deg - 90)
            d1_lat, d1_lon = self.deslocar_ponto(c1_lat, c1_lon, largura1, azimute_rampa_deg + 90)
            e2_lat, e2_lon = self.deslocar_ponto(c2_lat, c2_lon, largura2, azimute_rampa_deg - 90)
            d2_lat, d2_lon = self.deslocar_ponto(c2_lat, c2_lon, largura2, azimute_rampa_deg + 90)

            poligonos_cone.append([
                (e1_lat, e1_lon, alt1),
                (d1_lat, d1_lon, alt1),
                (d2_lat, d2_lon, alt2),
                (e2_lat, e2_lon, alt2),
                (e1_lat, e1_lon, alt1),
            ])
        return poligonos_cone

    # ---------- KML (Google Earth) ----------
    def gerar_kml(self, pontos_fato, pontos_tlof, poligonos_cone, rumo_verdadeiro=0.0):
        nome = xml_escape(self.nome_projeto)
        modo_plano = self._modo_plano()
        modo_cone = self._modo_cone()

        def coords(pontos):
            return "\n".join(f"              {p[1]:.8f},{p[0]:.8f},{p[2]:.2f}" for p in pontos)

        def poligono(titulo, estilo, pontos, modo):
            tess = "<tessellate>1</tessellate>\n        " if modo == "clampToGround" else ""
            return f"""    <Placemark>
      <name>{titulo}</name>
      {estilo}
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
    <name>{nome}</name>
    <LookAt>
      <longitude>{self.lon:.8f}</longitude>
      <latitude>{self.lat:.8f}</latitude>
      <altitude>0</altitude>
      <heading>{rumo_verdadeiro:.1f}</heading>
      <tilt>55</tilt>
      <range>220</range>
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
      <description>Latitude {self.lat:.6f}, longitude {self.lon:.6f}</description>
      <Point>
        <altitudeMode>clampToGround</altitudeMode>
        <coordinates>{self.lon:.8f},{self.lat:.8f},0</coordinates>
      </Point>
    </Placemark>
"""
        kml += poligono("Área de Segurança FATO", "<styleUrl>#estiloFato</styleUrl>", pontos_fato, modo_plano)
        kml += poligono("TLOF - Heliponto", "<styleUrl>#estiloTlof</styleUrl>", pontos_tlof, modo_plano)
        for idx, quad in enumerate(poligonos_cone):
            kml += poligono(f"Cone de Aproximação - Seção {idx + 1}", "<styleUrl>#estiloCone</styleUrl>", quad, modo_cone)
        kml += """  </Document>
</kml>
"""
        return kml

    # ---------- planta técnica ----------
    def gerar_planta(self, tamanho_tlof_m, rumo_verdadeiro):
        decl = self.calcular_declinacao_magnetica()
        rumo_mag = self.converter_rumo_verdadeiro_para_magnetico(rumo_verdadeiro)

        fig = Figure(figsize=(8.5, 11))
        ax = fig.subplots()
        ax.set_aspect('equal')
        ax.set_xlim(-65, 65)
        ax.set_ylim(-65, 65)

        raios_gradiente = np.linspace(60, 15, 10)
        for idx, r in enumerate(raios_gradiente):
            alpha_val = 0.08 + (len(raios_gradiente) - idx) * 0.025
            ax.add_patch(patches.Circle((0, 0), r, color='#2B6CB0', alpha=alpha_val, linewidth=0))

        # Direção de aproximação: rumo (0 = Norte, sentido horário) convertido para o ângulo do gráfico
        ang_centro = 90 - rumo_verdadeiro
        rad_rumo = math.radians(ang_centro)
        for i in range(6, 0, -1):
            dist_faixa = i * 9.0
            alfa_faixa = 0.06 + (i * 0.03)
            ax.add_patch(patches.Wedge((0, 0), dist_faixa, ang_centro - 12, ang_centro + 12,
                                       facecolor='#3182CE', alpha=alfa_faixa, edgecolor=None))

        lado_fato = tamanho_tlof_m * 1.25
        ax.add_patch(patches.Rectangle((-lado_fato / 2, -lado_fato / 2), lado_fato, lado_fato,
                                       linewidth=2, edgecolor='#E53E3E', facecolor='#FED7D7', alpha=0.6,
                                       linestyle='--', label='FATO de Segurança'))
        ax.add_patch(patches.Rectangle((-tamanho_tlof_m / 2, -tamanho_tlof_m / 2), tamanho_tlof_m, tamanho_tlof_m,
                                       linewidth=2.5, edgecolor='white', facecolor='#1A365D', alpha=0.98,
                                       label=f'TLOF Principal ({tamanho_tlof_m:g}m)'))

        def rot(x, y, ang_deg):
            rad = math.radians(ang_deg)
            c, s = math.cos(rad), math.sin(rad)
            return x * c - y * s, x * s + y * c

        # Triângulo tracejado orientador (rumo magnético)
        r_tri = 5.0
        pts_tri_base = []
        for j in range(3):
            ang = j * (2 * math.pi / 3) + math.pi / 2
            pts_tri_base.append((r_tri * math.cos(ang), r_tri * math.sin(ang)))
        pts_tri_base.append(pts_tri_base[0])
        pts_tri = [rot(px, py, rumo_mag) for px, py in pts_tri_base]
        for j in range(3):
            ax.plot([pts_tri[j][0], pts_tri[j + 1][0]], [pts_tri[j][1], pts_tri[j + 1][1]],
                    color='white', linewidth=2.0, linestyle=(0, (5, 5)))

        # Letra H tracejada (rumo magnético)
        hw, hh = 1.8, 3.0
        h_seg_esq = [(-hw / 2, -hh / 2), (-hw / 2, hh / 2)]
        h_seg_dir = [(hw / 2, -hh / 2), (hw / 2, hh / 2)]
        h_seg_meio = [(-hw / 2, 0), (hw / 2, 0)]

        def desenhar_segmento_tracejado(p1, p2, ang_deg):
            x1, y1 = rot(p1[0], p1[1], ang_deg)
            x2, y2 = rot(p2[0], p2[1], ang_deg)
            passos = 6
            for k in range(passos):
                t1 = k / passos
                t2 = min(1.0, (k + 0.6) / passos)
                ax.plot([x1 + (x2 - x1) * t1, x1 + (x2 - x1) * t2],
                        [y1 + (y2 - y1) * t1, y1 + (y2 - y1) * t2], color='white', linewidth=2.0)

        for seg in (h_seg_esq, h_seg_dir, h_seg_meio):
            desenhar_segmento_tracejado(seg[0], seg[1], rumo_mag)

        # Peso máximo (rotacionado 180°)
        ax.text(-5.0, -3.5, f"{self.peso_kg / 1000:.1f}t", color='white', fontsize=6.0, fontweight='bold',
                ha='center', va='center', rotation=180,
                bbox=dict(boxstyle="square,pad=0.15", facecolor="#2B6CB0", edgecolor="white"))

        # Cota de tamanho (rotacionada 180°, borda superior direita)
        ax.text(tamanho_tlof_m / 2 - 4.5, tamanho_tlof_m / 2 - 2.0, f"{int(tamanho_tlof_m)} m", color='white',
                fontsize=9, fontweight='bold', ha='center', va='center', rotation=180,
                bbox=dict(boxstyle="square,pad=0.2", facecolor="#1A365D", edgecolor="white"))

        # Duas setas no canto superior esquerdo
        ax.annotate('', xy=(-3.0, 5.0), xytext=(-3.0, 8.0), arrowprops=dict(arrowstyle="->", color="white", lw=2.5))
        ax.annotate('', xy=(-6.5, 5.0), xytext=(-6.5, 2.0), arrowprops=dict(arrowstyle="->", color="white", lw=2.5))

        # Biruta no canto inferior esquerdo, logo fora da TLOF
        biruta_x, biruta_y = -12.5, -12.5
        ax.plot([biruta_x, biruta_x], [biruta_y, biruta_y + 3.0], color='black', linewidth=1.5)
        ax.add_patch(patches.Polygon([[biruta_x, biruta_y + 3.0], [biruta_x + 3.0, biruta_y + 2.2],
                                      [biruta_x + 3.0, biruta_y + 0.8]], color='#DD6B20'))
        ax.text(biruta_x + 1.5, biruta_y + 4.0, 'BIRUTA', fontsize=5, fontweight='bold', color='white', ha='center',
                bbox=dict(boxstyle="square,pad=0.15", facecolor="#1A365D", edgecolor="white"))

        rx = 52 * math.cos(rad_rumo)
        ry = 52 * math.sin(rad_rumo)
        ax.plot([0, rx], [0, ry], color='#2B6CB0', linestyle='-', linewidth=3,
                label=f'Eixo Aprox: {rumo_verdadeiro:g}°V / {rumo_mag}°M')

        ax.set_title(f"AEROSIGMA - PLANTA TÉCNICA DE HELIPONTO\nProjeto: {self.nome_projeto}",
                     fontsize=12, fontweight='bold', pad=20)
        ax.legend(loc='lower left', fontsize=8)
        ax.grid(True, linestyle=':', alpha=0.6)

        alt_txt = f"{self.alt_m:.1f} m (MSL)" if self.alt_m is not None else "não informada"
        info_text = (
            f" ESPECIFICAÇÕES TÉCNICAS DA INFRAESTRUTURA:\n"
            f" -------------------------------------------------------------------\n"
            f" Coordenadas do Centro : Lat {self.lat:.6f}° | Lon {self.lon:.6f}°\n"
            f" Altitude de Referência  : {alt_txt}\n"
            f" Peso Máx. da Aeronave (MTOW): {self.peso_kg:,.1f} kg\n"
            f" Dimensão do Heliponto (TLOF): {tamanho_tlof_m:g} metros\n"
            f" Declinação Magnética  : {decl}° W\n"
            f" Orientação Rumo       : {rumo_verdadeiro:g}° (Verdadeiro) -> {rumo_mag}° (Magnético)\n"
            f" Norma Reguladora      : RBAC 154 / ICA 63-19\n"
        )
        fig.text(0.12, 0.08, info_text, fontsize=9,
                 bbox=dict(boxstyle="round,pad=0.5", facecolor="#EDF2F7", edgecolor="#CBD5E0"))

        fig.tight_layout()
        fig.subplots_adjust(bottom=0.31)
        return fig

    @staticmethod
    def figura_para_pdf(fig):
        buf = io.BytesIO()
        with PdfPages(buf) as pdf:
            pdf.savefig(fig)
        return buf.getvalue()

    @staticmethod
    def figura_para_png(fig, dpi=110):
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=dpi)
        return buf.getvalue()


def gerar_arquivos(lat, lon, tlof, peso, rumo, nome, altura_solo, referencia, auto_alt, alt_manual):
    """Gera PDF, KML e ZIP na memória (nada é gravado em disco) e devolve tudo num dicionário."""
    alt, alt_origem = None, "não informada"
    if auto_alt:
        alt = buscar_altitude(lat, lon)
        if alt is not None:
            alt_origem = "buscada automaticamente"
    elif alt_manual is not None:
        alt, alt_origem = float(alt_manual), "digitada por você"

    modo = "msl" if (referencia == REF_MSL and alt is not None) else "solo"
    engine = AerosigmaEngine(lat, lon, alt, nome_projeto=nome, peso_kg=peso,
                             altura_solo_m=altura_solo, referencia_altura=modo)
    fato = engine.gerar_fato_tlof_personalizada(tlof)
    tlof_pts = engine.gerar_geometria_tlof_e_marcas(tlof)
    cone = engine.gerar_cone_aproximacao_3d(azimute_rampa_deg=rumo)

    kml = engine.gerar_kml(fato, tlof_pts, cone, rumo_verdadeiro=rumo).encode("utf-8")
    fig = engine.gerar_planta(tlof, rumo)
    pdf = engine.figura_para_pdf(fig)
    png = engine.figura_para_png(fig)

    base = nome_arquivo_seguro(nome)
    nome_pdf, nome_kml, nome_zip = f"Planta_Tecnica_{base}.pdf", f"{base}.kml", f"{base}_completo.zip"
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(nome_pdf, pdf)
        z.writestr(nome_kml, kml)

    return {
        "pdf": pdf, "kml": kml, "png": png, "zip": zbuf.getvalue(),
        "nome_pdf": nome_pdf, "nome_kml": nome_kml, "nome_zip": nome_zip,
        "nome": nome, "lat": lat, "lon": lon, "tlof": tlof, "peso": peso, "rumo": rumo,
        "rumo_mag": engine.converter_rumo_verdadeiro_para_magnetico(rumo),
        "altura_solo": altura_solo, "alt": alt, "alt_origem": alt_origem,
        "modo": "absoluta (nível do mar)" if modo == "msl" else "acima do chão",
    }


# ======================================================================
# Tela (Streamlit)
# ======================================================================
def reiniciar():
    (getattr(st, "rerun", None) or st.experimental_rerun)()


def iniciar_estado():
    padroes = {
        "lat": LAT_EXEMPLO, "lon": LON_EXEMPLO, "w_lat": LAT_EXEMPLO, "w_lon": LON_EXEMPLO,
        "w_alt": 0.0, "posicao_definida": False, "origem_posicao": "", "ultimo_gps": None,
        "precisao_gps": None, "ultimo_clique": None, "resultado": None,
    }
    for k, v in padroes.items():
        st.session_state.setdefault(k, v)


def definir_posicao(lat, lon, origem=""):
    """Pede para trocar a posição. É aplicada no início da próxima execução (antes de criar os campos)."""
    st.session_state["_pendente"] = {"lat": float(lat), "lon": float(lon), "origem": origem}


def aplicar_pendencia():
    p = st.session_state.pop("_pendente", None)
    if p:
        st.session_state.lat = st.session_state.w_lat = p["lat"]
        st.session_state.lon = st.session_state.w_lon = p["lon"]
        st.session_state.posicao_definida = True
        st.session_state.origem_posicao = p["origem"]


def mover(azimute):
    """Ajuste fino: anda alguns metros na direção escolhida."""
    passo = float(st.session_state.get("passo_ajuste", 1))
    lat, lon = deslocar_ponto(st.session_state.lat, st.session_state.lon, passo, azimute)
    definir_posicao(lat, lon, "ajuste fino")


def mostrar_imagem(img, **kw):
    try:
        st.image(img, use_container_width=True, **kw)
    except TypeError:
        st.image(img, use_column_width=True, **kw)


MIMES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


def achar_capa():
    for nome in NOMES_CAPA:
        p = PASTA / nome
        if p.exists():
            return p
    return None


_cache = getattr(st, "cache_data", None) or (lambda **kw: (lambda f: f))


@_cache(show_spinner=False)
def fundo_base64(caminho, assinatura_arquivo):
    """Foto desfocada e escurecida, em JPEG leve, para usar de fundo. Se der qualquer erro, usa a foto original."""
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


def css_fundo(b64, mime):
    return f"""<style>
.stApp {{ background-image: url("data:{mime};base64,{b64}") !important; background-size: cover !important;
         background-position: center !important; background-attachment: fixed !important; }}
[data-testid="stHeader"] {{ background: transparent !important; }}
.block-container {{ background: rgba(255,255,255,0.90); border-radius: 18px;
                   padding: 2rem 1.5rem 3rem 1.5rem !important; margin-top: 1rem; margin-bottom: 1rem; }}
@media (prefers-color-scheme: dark) {{ .block-container {{ background: rgba(14,17,23,0.88); }} }}
</style>"""


def aplicar_fundo():
    p = achar_capa()
    if FUNDO_COM_FOTO and p:
        b64, mime = fundo_base64(str(p), (p.stat().st_mtime_ns, p.stat().st_size))
        st.markdown(css_fundo(b64, mime), unsafe_allow_html=True)


def mostrar_capa():
    p = achar_capa() if CAPA_NO_TOPO else None
    if not p:
        return
    mime = MIMES[p.suffix.lower()]
    b64 = base64.b64encode(p.read_bytes()).decode()
    st.markdown(
        f'<div style="text-align:center;margin-bottom:14px">'
        f'<img src="data:{mime};base64,{b64}" '
        f'style="width:100%;max-width:440px;border-radius:14px;box-shadow:0 4px 14px rgba(0,0,0,.25)"></div>',
        unsafe_allow_html=True)


def mapa_confirmacao(lat, lon, tlof, rumo):
    """Mapa de satélite com o heliponto desenhado no tamanho real, para conferir se caiu no lugar certo."""
    eng = AerosigmaEngine(lat, lon, None)
    fato = eng.gerar_fato_tlof_personalizada(tlof)
    area = eng.gerar_geometria_tlof_e_marcas(tlof)
    m = folium.Map(location=[lat, lon], zoom_start=20 if tlof <= 20 else 19, max_zoom=21, tiles=None, control_scale=True)
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Imagens: Esri, Maxar, Earthstar Geographics", name="Satélite", max_zoom=21, max_native_zoom=19,
    ).add_to(m)
    folium.Polygon([(p[0], p[1]) for p in fato], color="#E53E3E", weight=2, dash_array="6",
                   fill=True, fill_opacity=0.15, tooltip="Área de segurança (FATO)").add_to(m)
    folium.Polygon([(p[0], p[1]) for p in area], color="white", weight=2, fill=True,
                   fill_color="#1A365D", fill_opacity=0.75, tooltip="Área de pouso (TLOF)").add_to(m)
    fim = deslocar_ponto(lat, lon, 60, rumo)
    folium.PolyLine([(lat, lon), fim], color="#63B3ED", weight=4, tooltip="Direção de aproximação").add_to(m)
    folium.Marker([lat, lon], tooltip="Centro do heliponto").add_to(m)
    return m


def chamar_st_folium(m, chave):
    try:
        return st_folium(m, height=420, use_container_width=True, returned_objects=["last_clicked"], key=chave)
    except TypeError:
        return st_folium(m, height=420, width=700, returned_objects=["last_clicked"], key=chave)


def main():
    st.set_page_config(page_title="Aerosigma - Helipontos", page_icon="🚁", layout="centered",
                       initial_sidebar_state="collapsed")
    iniciar_estado()
    aplicar_pendencia()

    aplicar_fundo()
    mostrar_capa()
    st.title("🚁 AEROSIGMA")
    st.subheader("Gerador de Heliponto")
    st.write("Em poucos passos você recebe a **planta técnica (PDF)** e o **arquivo para o Google Earth (KML)** do seu heliponto.")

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
            "- **FATO**: a área de segurança em volta da TLOF (aqui, 25% maior que a TLOF).\n"
            "- **MTOW**: o peso máximo de decolagem do helicóptero, escrito no manual dele.\n"
            "- **Direção de aproximação**: de que lado fica o corredor livre de obstáculos para o helicóptero "
            "chegar e sair. 0° é Norte, 90° é Leste, 180° é Sul e 270° é Oeste.")

    # ------------------------------------------------------------ 1) LOCAL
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

    # ------------------------------------------------------------ 2) TAMANHO E PESO
    st.header("2️⃣ Tamanho e peso")
    escolha_peso = st.selectbox("Peso máximo do helicóptero (MTOW)", list(OPCOES_PESO), index=1,
                                help="Está no manual do helicóptero. Na dúvida, use o maior que vai pousar aqui.")
    peso = OPCOES_PESO[escolha_peso]
    escolha_tam = st.selectbox("Tamanho da área de pouso (TLOF)", list(OPCOES_TAMANHO), index=1,
                               help="Lado do quadrado onde o helicóptero pousa.")
    tlof = OPCOES_TAMANHO[escolha_tam]
    onde = st.radio("O heliponto fica...", ["No chão (térreo)", "Em cima de uma construção (laje, prédio)"], key="onde")
    altura_solo = 0.0
    if onde.startswith("Em cima"):
        altura_solo = float(st.number_input("Altura do piso do heliponto em relação ao chão (metros)",
                                            min_value=0.0, max_value=500.0, value=10.0, step=0.5, key="w_altura"))

    # ------------------------------------------------------------ 3) DIREÇÃO
    st.header("3️⃣ Direção de aproximação")
    rumo = float(st.slider("Direção (em graus)", 0, 359, 140, key="rumo_aprox",
                           help="0° = Norte, 90° = Leste, 180° = Sul, 270° = Oeste."))
    rumo_mag = AerosigmaEngine(lat, lon, None).converter_rumo_verdadeiro_para_magnetico(rumo)
    st.caption(f"Direção escolhida: **{rumo:.0f}° ({nome_direcao(rumo)})** — equivale a {rumo_mag}° no rumo magnético.")

    # ------------------------------------------------------------ 4) MAPA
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
    c1, c2, c3, c4 = st.columns(4)
    c1.button("⬆️ Norte", on_click=mover, args=(0,), use_container_width=True, key="mv_n")
    c2.button("⬇️ Sul", on_click=mover, args=(180,), use_container_width=True, key="mv_s")
    c3.button("⬅️ Oeste", on_click=mover, args=(270,), use_container_width=True, key="mv_o")
    c4.button("➡️ Leste", on_click=mover, args=(90,), use_container_width=True, key="mv_l")

    with st.expander("❓ O heliponto saiu no lugar errado (por exemplo, na rua)?"):
        st.markdown(
            "- O **GPS do celular** erra de 5 a 30 metros, principalmente em cima de prédios. "
            "Use o mapa acima e **toque no centro certo** do heliponto.\n"
            "- Ou use a aba **Colar do Google Maps**: segure o dedo no centro do heliponto no Google Maps e cole os números.\n"
            "- Se o heliponto fica **em cima de uma construção**, marque isso no passo 2 e informe a altura. "
            "Assim o desenho aparece na altura certa no Google Earth.")

    # ------------------------------------------------------------ 5) GERAR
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
                                  help="'Acima do chão' acompanha o terreno do Google Earth e evita o desenho flutuando "
                                       "ou afundado. Use 'absoluta' só se o projeto exigir altitude em relação ao nível do mar.")
    nome_final = (nome_proj or "").strip() or f"Heliponto {tlof:g}m - {peso / 1000:g}t"
    assinatura = (round(lat, 6), round(lon, 6), tlof, peso, rumo, altura_solo, referencia, nome_final, auto_alt, alt_manual)

    if st.button("🚀 Gerar planta e arquivo do Google Earth", type="primary", use_container_width=True, key="btn_gerar"):
        with st.spinner("Gerando os arquivos..."):
            resultado = gerar_arquivos(lat, lon, tlof, peso, rumo, nome_final, altura_solo, referencia, auto_alt, alt_manual)
        resultado["assinatura"] = assinatura
        st.session_state.resultado = resultado   # fica guardado: baixar não apaga nada

    # ------------------------------------------------------------ 6) BAIXAR
    res = st.session_state.resultado
    if res:
        st.header("6️⃣ Baixe seus arquivos")
        if res["assinatura"] != assinatura:
            st.warning("Você mudou alguma configuração depois de gerar. Os arquivos abaixo são da versão anterior: "
                       "toque em **Gerar** de novo para atualizar.")
        else:
            st.success("✅ Pronto! Baixe os arquivos abaixo. Você pode baixar quantas vezes quiser.")
        mostrar_imagem(res["png"], caption="Pré-visualização da planta")
        st.download_button("📄 Baixar a planta (PDF)", res["pdf"], file_name=res["nome_pdf"],
                           mime="application/pdf", key="dl_pdf", use_container_width=True)
        st.download_button("🌍 Baixar para o Google Earth (KML)", res["kml"], file_name=res["nome_kml"],
                           mime="application/vnd.google-earth.kml+xml", key="dl_kml", use_container_width=True)
        st.download_button("📦 Baixar tudo de uma vez (ZIP)", res["zip"], file_name=res["nome_zip"],
                           mime="application/zip", key="dl_zip", use_container_width=True)

        alt_txt = f"{res['alt']:.1f} m ({res['alt_origem']})" if res["alt"] is not None else "não informada"
        st.caption(f"Projeto: {res['nome']} • Local: {res['lat']:.6f}, {res['lon']:.6f} • TLOF {res['tlof']:g} m • "
                   f"{res['peso'] / 1000:g} t • Aproximação {res['rumo']:.0f}° ({res['rumo_mag']}° magnético) • "
                   f"Altura no Google Earth: {res['modo']}"
                   + (f", piso a {res['altura_solo']:g} m do chão" if res["altura_solo"] > 0 else "")
                   + f" • Altitude do terreno: {alt_txt}")
        if res["alt"] is None and auto_alt:
            st.info("Não consegui buscar a altitude do terreno (sem internet?). A planta mostra 'não informada'. "
                    "Se precisar dela, desmarque a busca automática em Opções avançadas e digite o valor.")
        with st.expander("🌍 Como abrir no Google Earth?"):
            st.markdown(
                "- **No computador:** acesse earth.google.com, abra o menu ☰, vá em **Projetos** e importe o arquivo KML.\n"
                "- **No celular:** toque no arquivo baixado e escolha **Abrir com Google Earth**.\n"
                "- O Google Earth já abre aproximado no heliponto.")


if __name__ == "__main__":
    main()
