#!/usr/bin/env python3
"""Inteligência de mercado de licitações públicas (produtos, serviços, obras e software) a partir do PNCP.

Dados abertos, sem login.

Só usa a biblioteca padrão do Python 3.9+.

Uso:
  python3 pncp_intel.py coletar --de 2026-09-01 --ate 2026-11-30   # editais + contratos, dia a dia
  python3 pncp_intel.py metricas                                   # gera metricas.json a partir do banco
  python3 pncp_intel.py painel                                     # gera painel.html a partir de metricas.json
  python3 pncp_intel.py diario                                     # coleta ontem + metricas + painel (para agendar)
  python3 pncp_intel.py retroativo --ate 2026-01 --max-horas 5     # histórico mês a mês, do mais recente para trás

O banco fica em pncp.db (SQLite). A coleta é idempotente: um dia/modalidade já coletado é pulado.
"""
import argparse
import datetime as dt
import gzip
import http.client
import json
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

BASE = "https://pncp.gov.br/api/consulta/v1"
AQUI = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("PNCP_DB", os.path.join(AQUI, "pncp.db"))
INTERVALO = float(os.environ.get("PNCP_INTERVALO", "5"))  # segundos entre chamadas (~12/min)

# Modalidades (tabela de domínio do PNCP). Software aparece sobretudo nestas.
MODALIDADES = {
    1: "Leilão eletrônico", 2: "Diálogo competitivo", 3: "Concurso", 4: "Concorrência eletrônica",
    5: "Concorrência presencial", 6: "Pregão eletrônico", 7: "Pregão presencial", 8: "Dispensa",
    9: "Inexigibilidade", 10: "Manifestação de interesse", 11: "Pré-qualificação", 12: "Credenciamento",
    13: "Leilão presencial",
}
# Modalidades com disputa entre empresas (a visão "competitivas" do painel).
COMPETITIVAS = {1, 2, 3, 4, 5, 6, 7, 13}  # ids; ficam de fora dispensa, inexigibilidade, credenciamento etc.
GUARDAR_BRUTO = os.environ.get("PNCP_BRUTO") == "1"  # JSON original de cada registro (aumenta muito o banco)
ESFERA = {"F": "Federal", "E": "Estadual", "M": "Municipal", "D": "Distrital"}

# ---------------------------------------------------------------- HTTP

_ultima = [0.0]
_trava = threading.Lock()  # o intervalo vale para todas as threads juntas
_ritmo = [INTERVALO]  # intervalo atual; sobe quando o PNCP limita (HTTP 429) e desce devagar quando volta a responder


def get_json(caminho, params, tentativas=7):
    url = f"{caminho if caminho.startswith('http') else BASE + caminho}?{urllib.parse.urlencode(params)}"
    espera = 10
    for i in range(tentativas):
        with _trava:
            delta = time.time() - _ultima[0]
            if delta < _ritmo[0]:
                time.sleep(_ritmo[0] - delta)
            _ultima[0] = time.time()
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "pncp-intel/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                if r.status == 204:
                    return {"data": [], "totalPaginas": 0, "totalRegistros": 0}
                with _trava:
                    _ritmo[0] = max(INTERVALO, _ritmo[0] * 0.997)
                corpo = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    corpo = gzip.decompress(corpo)
                if not corpo.strip():
                    return {"data": [], "totalPaginas": 0, "totalRegistros": 0}
                return json.loads(corpo)
        except urllib.error.HTTPError as e:
            if e.code == 204:
                return {"data": [], "totalPaginas": 0, "totalRegistros": 0}
            if e.code == 429:
                # Limite de chamadas: em vez de insistir no mesmo ritmo, todas as threads passam a ir mais devagar.
                with _trava:
                    _ritmo[0] = min(8.0, _ritmo[0] * 1.5 + 0.5)
                try:
                    pedido = int(e.headers.get("Retry-After") or 0)
                except ValueError:
                    pedido = 0
                pausa = max(pedido, 45 if i == 0 else espera)
                print(f"  HTTP 429, esperando {pausa}s, ritmo {_ritmo[0]:.1f}s ({i + 1}/{tentativas})", file=sys.stderr)
                time.sleep(pausa)
                espera = 30 if i == 0 else min(espera * 2, 300)  # 45 s, depois 30, 60, 120...
                continue
            if e.code in (500, 502, 503, 504):
                print(f"  HTTP {e.code}, esperando {espera}s ({i + 1}/{tentativas})", file=sys.stderr)
                time.sleep(espera)
                espera = min(espera * 2, 300)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ConnectionError,
                http.client.HTTPException) as e:  # inclui "Remote end closed connection"
            print(f"  erro {e!r}, esperando {espera}s ({i + 1}/{tentativas})", file=sys.stderr)
            time.sleep(espera)
            espera = min(espera * 2, 300)
    raise RuntimeError(f"falhou depois de {tentativas} tentativas: {url}")


# ---------------------------------------------------------------- banco

ESQUEMA = """
CREATE TABLE IF NOT EXISTS contratacao (
  id TEXT PRIMARY KEY,            -- numeroControlePNCP
  data_publicacao TEXT, data_abertura TEXT, data_encerramento TEXT,
  modalidade_id INTEGER, modalidade TEXT, srp INTEGER, situacao TEXT,
  orgao_cnpj TEXT, orgao TEXT, esfera TEXT, uf TEXT, municipio TEXT, codigo_ibge TEXT,
  objeto TEXT, info TEXT, valor_estimado REAL, valor_homologado REAL,
  plataforma TEXT,                -- usuarioNome: sistema/plataforma que publicou no PNCP
  link_origem TEXT, bruto TEXT
);
CREATE TABLE IF NOT EXISTS contrato (
  id TEXT PRIMARY KEY,            -- numeroControlePNCP do contrato
  id_compra TEXT, data_publicacao TEXT, data_assinatura TEXT,
  vigencia_inicio TEXT, vigencia_fim TEXT, categoria_processo TEXT, tipo_contrato TEXT,
  orgao_cnpj TEXT, orgao TEXT, esfera TEXT, uf TEXT, municipio TEXT,
  objeto TEXT, valor_global REAL, valor_inicial REAL,
  fornecedor_ni TEXT, fornecedor TEXT, tipo_pessoa TEXT, bruto TEXT
);
CREATE TABLE IF NOT EXISTS item (
  id_compra TEXT, numero INTEGER, descricao TEXT, material_servico TEXT, ncm TEXT, ncm_desc TEXT,
  quantidade REAL, unidade TEXT, valor_unitario REAL, valor_total REAL, situacao TEXT, beneficio TEXT,
  PRIMARY KEY (id_compra, numero));
CREATE TABLE IF NOT EXISTS item_coleta (id_compra TEXT PRIMARY KEY, itens INTEGER, em TEXT);
CREATE TABLE IF NOT EXISTS coleta (
  endpoint TEXT, dia TEXT, modalidade INTEGER, paginas INTEGER, registros INTEGER, em TEXT,
  PRIMARY KEY (endpoint, dia, modalidade)
);
"""


def abrir():
    con = sqlite3.connect(DB, timeout=300)  # várias cargas em paralelo esperam a vez de gravar
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(ESQUEMA)
    return con


def _txt(v):
    return (v or "").strip() if isinstance(v, str) else v


def salvar_contratacao(con, r):
    o = r.get("orgaoEntidade") or {}
    u = r.get("unidadeOrgao") or {}
    con.execute(
        "INSERT OR REPLACE INTO contratacao VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            r.get("numeroControlePNCP"), r.get("dataPublicacaoPncp"), r.get("dataAberturaProposta"),
            r.get("dataEncerramentoProposta"), r.get("modalidadeId"), r.get("modalidadeNome"),
            1 if r.get("srp") else 0, r.get("situacaoCompraNome"), o.get("cnpj"), o.get("razaoSocial"),
            o.get("esferaId"), u.get("ufSigla"), u.get("municipioNome"), u.get("codigoIbge"),
            _txt(r.get("objetoCompra")), _txt(r.get("informacaoComplementar")),
            r.get("valorTotalEstimado"), r.get("valorTotalHomologado"), r.get("usuarioNome"),
            r.get("linkSistemaOrigem"), json.dumps(r, ensure_ascii=False) if GUARDAR_BRUTO else None,
        ),
    )


def salvar_contrato(con, r):
    o = r.get("orgaoEntidade") or {}
    u = r.get("unidadeOrgao") or {}
    con.execute(
        "INSERT OR REPLACE INTO contrato VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            r.get("numeroControlePNCP"), r.get("numeroControlePncpCompra"), r.get("dataPublicacaoPncp"),
            r.get("dataAssinatura"), r.get("dataVigenciaInicio"), r.get("dataVigenciaFim"),
            (r.get("categoriaProcesso") or {}).get("nome"), (r.get("tipoContrato") or {}).get("nome"),
            o.get("cnpj"), o.get("razaoSocial"), o.get("esferaId"), u.get("ufSigla"), u.get("municipioNome"),
            _txt(r.get("objetoContrato")), r.get("valorGlobal"), r.get("valorInicial"),
            r.get("niFornecedor"), r.get("nomeRazaoSocialFornecedor"), r.get("tipoPessoa"),
            json.dumps(r, ensure_ascii=False) if GUARDAR_BRUTO else None,
        ),
    )


# ---------------------------------------------------------------- coleta


def coletar_dia(con, dia, so_software=False):
    d = dia.strftime("%Y%m%d")
    for mod in MODALIDADES:
        if con.execute("SELECT 1 FROM coleta WHERE endpoint='publicacao' AND dia=? AND modalidade=?", (d, mod)).fetchone():
            continue
        pag, total_pag, n = 1, 1, 0
        while pag <= total_pag:
            js = get_json("/contratacoes/publicacao", {
                "dataInicial": d, "dataFinal": d, "codigoModalidadeContratacao": mod,
                "pagina": pag, "tamanhoPagina": 50})
            total_pag = js.get("totalPaginas") or 0
            for r in js.get("data") or []:
                if not so_software or e_software(f"{r.get('objetoCompra') or ''} {r.get('informacaoComplementar') or ''}"):
                    salvar_contratacao(con, r)
                    n += 1
            pag += 1
        con.execute("INSERT OR REPLACE INTO coleta VALUES ('publicacao',?,?,?,?,?)",
                    (d, mod, total_pag, n, dt.datetime.now().isoformat(timespec="seconds")))
        con.commit()
        print(f"{dia} {MODALIDADES[mod]}: {total_pag} págs, {n} guardados")
    # contratos do dia (tamanhoPagina maior)
    if not con.execute("SELECT 1 FROM coleta WHERE endpoint='contratos' AND dia=?", (d,)).fetchone():
        pag, total_pag, n = 1, 1, 0
        while pag <= total_pag:
            js = get_json("/contratos", {"dataInicial": d, "dataFinal": d, "pagina": pag, "tamanhoPagina": 500})
            total_pag = js.get("totalPaginas") or 0
            for r in js.get("data") or []:
                if not so_software or e_software(r.get("objetoContrato") or ""):
                    salvar_contrato(con, r)
                    n += 1
            pag += 1
        con.execute("INSERT OR REPLACE INTO coleta VALUES ('contratos',?,0,?,?,?)",
                    (d, total_pag, n, dt.datetime.now().isoformat(timespec="seconds")))
        con.commit()
        print(f"{dia} contratos: {total_pag} págs, {n} guardados")


# ---------------------------------------------------------------- classificação


def norm(s):
    s = re.sub(r"\[[^\]]{0,60}\]", " ", s or "")  # tira etiquetas como "[Portal de Compras Públicas]"
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return " " + re.sub(r"[^a-z0-9]+", " ", s) + " "


# Termos que, sozinhos, já indicam software.
FORTES = [
    "software", "softwares", " saas ", "licenca de uso", "licencas de uso", "licenciamento de uso",
    "cessao de direito de uso", "cessao de uso", "sistema informatizado",
    "sistemas informatizados", "sistema web", "plataforma web", "plataforma digital", "aplicativo",
    "aplicativos", " app ", "fabrica de software", "desenvolvimento de sistema", "sistema de gestao",
    "sistemas de gestao", "solucao tecnologica", "solucao de tecnologia", "solucao integrada de gestao",
    "service desk", "help desk", "computacao em nuvem", " nuvem ", " cloud ", "hospedagem de",
    "datacenter", "data center", "business intelligence", "inteligencia artificial", "chatbot",
    "portal da transparencia", "sitio eletronico", "website", "prontuario eletronico",
    "gestao eletronica de documentos", " ged ", "nota fiscal de servicos eletronica", " nfs e ", " nfse ",
    "power bi", "microsoft 365", "office 365", "google workspace", "antivirus", "firewall",
    "geoprocessamento", "assinatura digital", "assinatura eletronica", "certificado digital",
    "tecnologia da informacao", "solucao de ti", "servicos de ti",
]
# "sistema"/"plataforma" só contam com algum destes por perto.
CONTEXTO = ["gestao", "informat", "web", "licenc", "locacao", "implantacao", "migracao de dados",
            "suporte tecnico", "manutencao corretiva e evolutiva", "dados", "digital", "online", "on line",
            "integrado", "modulos", "conversao de dados", "treinamento de usuarios"]
EXCLUIR = [
    "sistema de abastecimento", "sistema de esgot", "sistema de som", "fotovolta", "energia solar",
    "sistema de iluminacao", "sistema viario", "ar condicionado", "climatizacao", "combate a incendio",
    "sistema de drenagem", "sistema de aquecimento", "sistema de irrigacao", "sistema de bombeamento",
    "sistema construtivo", "sistema de freio", "sistema de cobertura", "sistema de protecao contra descargas",
    "manutencao de computadores", "manutencao e reparo de computadores", "aquisicao de computadores",
    "toner", "cartucho", "impressora", "notebook", "material de informatica", "materiais de microinformatica",
    "equipamentos de informatica", "mobiliario", "veiculo", "pneus", "combustivel", "medicamento",
    "genero alimenticio", "generos alimenticios", "material de expediente", "cftv", "cameras de video",
    "sistema de armazenamento", "dosagem", "tratamento de agua", "acustica", "sonorizacao", "iluminacao",
    "pavimentac", "recapeamento", "execucao de obra", "obra de", "reconstrucao", "construcao de",
    "inflavel", "analises clinicas", "digitadores",
]


def e_software(texto):
    t = norm(texto)
    if any(x in t for x in EXCLUIR) and not any(x in t for x in ("software", "licenca de uso", "sistema informatizado")):
        return False
    if any(x in t for x in FORTES):
        return True
    if (" sistema" in t or " plataforma" in t) and any(c in t for c in CONTEXTO):
        return True
    if " portal" in t and any(c in t for c in ("instalacao", "configuracao", "migracao", "hospedagem", "desenvolvimento")):
        return True
    return False


# Subcategorias de software. Ordem importa: a primeira que casar vence.
SUB_SOFTWARE = [
    ("Licenças de terceiros (Microsoft, Adobe etc.)", [
        "microsoft", "office 365", "windows", "adobe", "autocad", "autodesk", "antivirus", "power bi",
        "google workspace", "oracle", "vmware", "kaspersky", "sophos", "fortinet", "veeam", "red hat",
        "corel", "sketchup", "arcgis", "esri", "qgis"]),
    ("Saúde", ["saude", "prontuario", "e sus", "esus", "farmacia", "hospitalar", "regulacao", "upa ", "ubs",
               "vigilancia sanitaria", "agendamento de consultas", "laboratori"]),
    ("Educação", ["escolar", "educacao", "educacional", "aluno", "ensino", "pedagogic", "merenda", "creche",
                  "biblioteca"]),
    ("Tributos e arrecadação", ["tribut", "arrecadac", "iptu", " iss ", "issqn", "nfs e", "nfse",
                                "nota fiscal de servicos", "divida ativa", "cadastro imobiliario", "itbi",
                                "fiscalizacao fazendaria", "cobranca"]),
    ("RH e folha de pagamento", ["folha de pagamento", "recursos humanos", "gestao de pessoas", "ponto eletronico",
                                 "registro de ponto", "previdencia", " rpps ", "esocial"]),
    ("Contabilidade, orçamento e compras", ["contabil", "contabilidade", "orcament", "tesouraria", "patrimon",
                                            "almoxarifado", "compras e licitac", "licitacoes e contratos",
                                            "frota", "controle interno", "prestacao de contas", " siconfi",
                                            "ppa ", "ldo ", "loa "]),
    ("Protocolo, GED e processo digital", [" ged ", "gestao eletronica de documentos", "protocolo",
                                           "processo eletronico", "processo administrativo eletronico",
                                           "assinatura digital", "assinatura eletronica", "digitalizacao",
                                           "gestao documental", "tramitacao"]),
    ("Portal, site, transparência e ouvidoria", ["portal", "sitio eletronico", "website", " site ",
                                                 "transparencia", "ouvidoria", " e sic ", "diario oficial",
                                                 "acesso a informacao"]),
    ("Legislativo (câmaras)", ["camara municipal", "legislativ", "sessao plenaria", "votacao eletronica",
                               "processo legislativo"]),
    ("Assistência social e habitação", ["assistencia social", "cadunico", "cad unico", "cras", "creas",
                                        "habitacao", "programa social"]),
    ("Desenvolvimento sob demanda e sustentação", ["fabrica de software", "desenvolvimento de software",
                                                   "desenvolvimento de sistema", "desenvolvimento de solucoes",
                                                   "sustentacao", "manutencao evolutiva", "pontos de funcao",
                                                   "ponto de funcao", " ust ", "servicos tecnicos especializados de ti"]),
    ("Nuvem, hospedagem e backup", ["nuvem", "cloud", "hospedagem", "datacenter", "data center", "backup",
                                    "colocation", "servidor virtual"]),
    ("BI, dados, IA e geoprocessamento", ["business intelligence", " bi ", "inteligencia artificial", "chatbot",
                                          "ciencia de dados", "analise de dados", "geoprocessamento",
                                          "georreferenc", "aerofotogram", "big data"]),
    ("Segurança da informação", ["seguranca da informacao", "firewall", "ciberseguranca", "ciber seguranca",
                                 "certificado digital", "lgpd", "pentest", "soc "]),
    ("Suporte e service desk", ["service desk", "help desk", "suporte tecnico", "atendimento ao usuario",
                                "outsourcing"]),
    ("Gestão pública integrada (ERP)", ["gestao publica", "gestao municipal", "sistema integrado",
                                        "solucao integrada", "erp", "sistemas de gestao", "sistema de gestao"]),
]


def sub_software(texto):
    t = norm(texto)
    for nome, termos in SUB_SOFTWARE:
        if any(x in t for x in termos):
            return nome
    return "Outros sistemas e softwares"


# Mercado todo. Software é decidido antes por e_software(). Ordem importa: a primeira que casar vence.
CATEGORIAS = [
    # contratos de décadas; valores enormes que distorcem as outras categorias
    ("Concessões e PPPs", ["parceria publico privada", " ppp ", "concessao administrativa", "concessao patrocinada",
        "concessao comum", "concessao de servico", "concessao do servico", "concessao dos servicos"]),
    ("Obras e serviços de engenharia", ["urbanizacao", "viaduto", "duplicacao", "construcao do", "construcao da", "semaforic", "poco tubular", "perfuracao de poco", "sinalizacao viaria", "sinalizacao horizontal", "sinalizacao vertical", "infraestrutura urbana", "adequacao do", "adequacao da", "isolamento termico", "redes de protecao", " obra", "pavimentac", "recapeamento", "reforma", "construcao de",
        "ampliacao", "engenharia", "drenagem", "terraplanagem", "edificac", "ponte", "calcamento",
        "asfalt", "saneamento", "esgot", "abastecimento de agua"]),
    ("Equipamentos médicos", ["equipamentos e materiais medico", "turbidimetro", "nebulizacao", "colchao hospitalar", "autoclave", "monitor multiparametrico", "equipamento medico", "equipamentos medicos", "equipamento hospitalar",
        "equipamentos hospitalares", "raio x", "ultrassom", "aparelho de", "desfibrilador", "cadeira de rodas"]),
    ("Medicamentos e material hospitalar", ["materiais hospitalares", "medicos hospitalares", "medico hospitalares", "hospitalares", "sutura", "glicemia", "insumos medicos", "enfermagem", "fios cirurgicos", "fio cirurgico", "dispositivos medicos", "medico hospitalar", "odontolog", "reagente", "ortoped", "material penso", "dieta enteral", "formula infantil", "medicament", "farmac", "material hospitalar", "insumos hospitalares",
        "material medico", "materiais medicos", "material odontolog", "laboratori", "ortese", "protese", "vacina",
        "soro", "curativo", "seringa", "luva de procedimento", "oxigenio medicinal"]),
    ("Serviços de saúde", ["cirurgia", "terapia", "ecocardiogra", "tomografia", "ressonancia", "lavanderia hospitalar", "home care", "oncolog", "ultrassonografia", "mamografia", "radiologia", "consultas medicas", "plantoes medicos", "plantao medico", "exames", "servicos medicos",
        "procedimentos cirurgicos", "credenciamento de clinicas", "hemodialise", "atendimento medico",
        "servicos de saude", "fisioterap", "psicolog"]),
    ("Alimentação", ["cafe ", "ovo ", "ovos", "suplementos alimentares", "nutricao", "cafe torrado", "cafe moido", "cafe em grao", "acucar", "padaria", "leite", "hortifrut", "frutas", "verduras", "pre mistura", "generos de alimentacao", "generos alimenticios", "genero alimenticio", "alimentacao escolar", "merenda", "alimentos",
        "hortifruti", "carne", "refeic", "lanche", "agricultura familiar", "cesta basica", "coffee break", "agua mineral"]),
    ("Combustível e lubrificantes", ["gas liquefeito", "gas de cozinha", "combustive", "gasolina", "diesel", "etanol", "lubrificante", "gas glp", " glp "]),
    ("Locação de veículos e transporte", ["locacao de veiculo", "transporte escolar", "transporte de pacientes",
        "fretamento", "transporte de passageiros", "locacao de maquinas", "locacao de caminh"]),
    ("Veículos, peças e manutenção de frota", ["automove", "viatura", "carros de combate", "sinalizacao veicular", "lubrificacao", "veiculo", " pneu", "pecas automotiv", "manutencao da frota",
        "manutencao de frota", "autopecas", "onibus", "caminhao", "ambulancia", "motocicleta", "maquinas pesadas",
        "retroescavadeira", "trator"]),
    ("Equipamentos de informática e telecom", ["audio e video", "audiovisua", "caixas de som", "caixa de som", "totens", "smart tv", "projetor", "projecao multimidia", "multimidia", "sistemas de audio", "smartphone", "celular", "materiais de informatica", "informatica", "radiocomunicacao", "radio comunicador", "computador", "notebook", "impressora", "toner", "cartucho",
        "microinformatica", "material de informatica", "equipamentos de informatica", "monitor", "nobreak",
        "servidores de rede", "switch", "telefonia", "internet", "link de dados", "fibra optica", "tablet", "cftv",
        "camera"]),
    ("Mobiliário e eletrodomésticos", ["colchonete", "carteira escolar", "carteiras escolares", "colchao", "colchoes", "poltrona", "eletroportate", "persiana", "cortina", "mobiliario", " moveis", "cadeira", "mesa ", "armario", "eletrodomestic",
        "ar condicionado", "geladeira", "refrigerador", "bebedouro", "fogao", "climatizacao"]),
    ("Educação, esporte e cultura", ["materiais escolares", "kits escolares", "educacao fisica", "materiais esportivos", "kit pedagogico", "kits pedagogicos", "paradidatic", "didatic", "parque infantil", "parques infantis", "playground", "material didatico", "material escolar", "uniforme", "kit escolar", "livros",
        "material esportivo", "brinquedo", "instrumentos musicais", "material pedagogico"]),
    ("Material de expediente e gráfico", ["material de expediente", " papel ", "material de escritorio", " grafic",
        "impressos", "material grafico", "envelope", "carimbo"]),
    ("Limpeza, higiene e descartáveis", ["materiais de limpeza", "higienizacao", "material de limpeza", "produtos de limpeza", "higiene", "descartave",
        "saneantes", "papel higienico", "copos"]),
    ("Material de construção e manutenção predial", ["extintor", "madeira", "chapa compensada", "material de pintura", "materiais de pintura", "hidraulic", "ferragens", "cimento", "areia", "brita", "bloquete", "telha", "vidro", "esquadria", "material eletrico", "material de construcao", "materiais de construcao",
        "material eletrico", "materiais eletricos", "material hidraulico", "tinta", "manutencao predial",
        "manutencao preventiva e corretiva", "iluminacao publica", "luminaria", "lampada"]),
    ("Mão de obra, limpeza e vigilância", ["dedetizacao", "desratizacao", "controle de pragas", "jardinagem", "lavanderia", "vigilancia", "seguranca patrimonial", "portaria", "limpeza e conservacao",
        "mao de obra", "dedicacao exclusiva", "terceirizacao", "zeladoria", "recepcao", "copeiragem"]),
    ("Eventos, shows e publicidade", ["natalin", "evento", " show", "apresentacao artistica", "festividade", "carnaval",
        "palco", "sonorizacao", "campeonato", "torneio", "arbitragem", "publicidade", "divulgacao", "propaganda", " banda ", "decoracao natalina"]),
    ("Consultoria, assessoria e capacitação", ["traducao", "concurso publico", "processo seletivo", "consultoria", "assessoria", "capacitacao", "treinamento", " curso",
        "auditoria", "pericia", "estudo tecnico", "projeto executivo", "elaboracao de projeto"]),
    ("Resíduos e meio ambiente", ["residuos", "coleta de lixo", "aterro", "lixo", "poda", "rocada", "varricao",
        "limpeza urbana", "meio ambiente"]),
    ("Agro e veterinária", [" racoes", "agricol", "sementes", "adubo", "fertilizante", "calcario", "veterinar", " racao",
        "insumos agricolas", " mudas"]),
    ("Energia e utilidades", ["energia eletrica", "fornecimento de energia", "agua e esgoto", "gas natural",
        "geracao de energia"]),
    ("Seguros, bancos e taxas", ["folha de pagamento", " seguro", "servicos bancarios", "folha de pagamento bancaria", "cartao alimentacao",
        "vale alimentacao", "vale transporte", "gerenciamento de frota com cartao"]),
    ("Locação de imóveis", ["locacao de imovel", "aluguel de imovel", "locacao de sala", "locacao de predio"]),
    # último recurso: compra genérica de bens, melhor que "Outros"
    ("Equipamentos e materiais diversos", ["equipamento", "material permanente", "materiais permanentes",
        "material de consumo", "materiais de consumo", "insumos", "utensilios", "ferramenta", "materiais", "material"]),
]
SOFTWARE = "Software e sistemas"


def categoria(texto):
    if e_software(texto):
        return SOFTWARE
    t = norm(texto)
    for nome, termos in CATEGORIAS:
        if any(x in t for x in termos):
            return nome
    return "Outros"


SERVICO = ["contratacao de empresa", "prestacao de servico", "prestacao de servicos", "servico de", "servicos de",
           "locacao", "manutencao", "execucao de", "consultoria", "assessoria", "credenciamento"]
PRODUTO = ["aquisicao", "fornecimento", "compra de", "registro de precos para aquisicao", "material", "materiais",
           "generos", "equipamento"]


OBRA = ["obra", "pavimentac", "recapeamento", "reforma", "construcao de", "ampliacao", "engenharia",
        "drenagem", "terraplanagem", "edificac", "asfalt", "calcamento"]


def tipo(texto):
    t = norm(texto)
    if any(x in t for x in OBRA):
        return "Obra"
    if any(x in t for x in ("aquisicao", "fornecimento", "compra de")) and "prestacao de servic" not in t:
        return "Produto"
    if any(x in t for x in SERVICO) or any(x in t for x in ("licenca", "contratacao", "subscricao", "assinatura")):
        return "Serviço"
    if any(x in t for x in PRODUTO):
        return "Produto"
    return "Indefinido"


# ---------------------------------------------------------------- métricas


def _data(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s[:19])
    except ValueError:
        try:
            return dt.datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None


def _pct(vals, p, casas=1):
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(vals) - 1)
    return round(vals[f] + (vals[c] - vals[f]) * (k - f), casas)


def resumo(vals):
    return {"n": len(vals), "p25": _pct(vals, .25), "mediana": _pct(vals, .5), "p75": _pct(vals, .75)}


# Acima disto, por esfera, o valor é tratado como erro de digitação e fica fora das somas.
TETO_VALOR = {"M": 1e9, "D": 1e9, "E": 2e10, "F": 5e10, "N": 5e10}


def _agregar(eds, cts, hoje):
    por_cat = defaultdict(lambda: {"qtd": 0, "valor": 0.0, "com_valor": 0, "prazo": [], "valores": []})
    por_sub = defaultdict(lambda: {"qtd": 0, "valor": 0.0, "valores": [], "prazo": []})
    por_uf = defaultdict(lambda: {"qtd": 0, "valor": 0.0})
    por_esfera, por_mod, por_mes, por_semana, por_tipo = Counter(), Counter(), Counter(), Counter(), Counter()
    valor_tipo = Counter()
    plataformas, compradores = Counter(), Counter()
    prazo_mod = defaultdict(list)
    cat_uf = defaultdict(Counter)
    abertos = []
    descartados = 0

    for e in eds:
        txt = f"{e['objeto'] or ''} {e['info'] or ''}"
        cat = categoria(txt)
        v = e["valor_estimado"] or 0
        v = v if v > 1 else 0
        if v > TETO_VALOR.get(e["esfera"], 5e10):  # valor digitado errado (ex.: R$ 893 bi numa prefeitura)
            v = 0
            descartados += 1
        c = por_cat[cat]
        c["qtd"] += 1
        if v:
            c["valor"] += v
            c["com_valor"] += 1
            c["valores"].append(v)
        pub, enc = _data(e["data_publicacao"]), _data(e["data_encerramento"])
        dias = None
        if pub and enc and enc > pub:
            dias = (enc - pub).total_seconds() / 86400
            if dias < 180:
                c["prazo"].append(dias)
                prazo_mod[e["modalidade"] or "?"].append(dias)
            else:
                dias = None
        if cat == SOFTWARE:
            sb = por_sub[sub_software(txt)]
            sb["qtd"] += 1
            if v:
                sb["valor"] += v
                sb["valores"].append(v)
            if dias is not None:
                sb["prazo"].append(dias)
        tp = tipo(txt)
        por_tipo[tp] += 1
        valor_tipo[tp] += v
        if pub:
            por_mes[pub.strftime("%Y-%m")] += 1
            por_semana[pub.isoweekday()] += 1
        uf = e["uf"] or "?"
        por_uf[uf]["qtd"] += 1
        por_uf[uf]["valor"] += v
        cat_uf[cat][uf] += 1
        por_esfera[ESFERA.get(e["esfera"], e["esfera"] or "?")] += 1
        por_mod[e["modalidade"] or "?"] += 1
        if e["plataforma"]:
            plataformas[e["plataforma"]] += 1
        compradores[f"{e['orgao']} ({e['uf']})"] += 1
        if enc and enc > hoje and e["modalidade_id"] in COMPETITIVAS:
            abertos.append({"id": e["id"], "orgao": e["orgao"], "uf": e["uf"], "categoria": cat,
                            "modalidade": e["modalidade"], "encerramento": e["data_encerramento"],
                            "valor": v or None, "objeto": (e["objeto"] or "")[:220]})

    vig_cat, ticket_cat = defaultdict(list), defaultdict(list)
    forn = defaultdict(lambda: {"qtd": 0, "valor": 0.0, "ufs": set(), "cats": Counter()})
    for k in cts:
        cat = categoria(k["objeto"] or "")
        i, f = _data(k["vigencia_inicio"]), _data(k["vigencia_fim"])
        if i and f and f > i:
            meses = (f - i).days / 30.44
            if meses <= 72:
                vig_cat[cat].append(meses)
        vg = k["valor_global"] or 0
        if vg > TETO_VALOR.get(k["esfera"], 5e10):
            vg = 0
        if vg > 1:
            ticket_cat[cat].append(vg)
        if k["tipo_pessoa"] == "PJ" and k["fornecedor"]:  # pessoas físicas ficam de fora (LGPD)
            fz = forn[(k["fornecedor_ni"], k["fornecedor"])]
            fz["qtd"] += 1
            fz["valor"] += vg if vg > 1 else 0
            fz["ufs"].add(k["uf"])
            fz["cats"][cat] += 1

    def linha_cat(nome, c, vig=None, tic=None, ufs=None):
        return {"categoria": nome, "qtd": c["qtd"], "valor_total": round(c["valor"]),
                "valor_mediano": _pct(c["valores"], .5), "prazo_dias": resumo(c["prazo"]),
                "vigencia_meses": resumo(vig or []), "ticket_contrato_mediano": _pct(tic or [], .5),
                "top_ufs": (ufs or Counter()).most_common(5)}

    return {
        "totais": {"editais": len(eds), "contratos": len(cts), "valor_estimado": round(sum(valor_tipo.values())),
                   "software": por_cat[SOFTWARE]["qtd"] if SOFTWARE in por_cat else 0,
                   "valores_descartados": descartados, "abertos_total": len(abertos)},
        "categorias": [linha_cat(n, c, vig_cat.get(n), ticket_cat.get(n), cat_uf[n])
                       for n, c in sorted(por_cat.items(), key=lambda x: -x[1]["valor"])],
        "software": [linha_cat(n, c) for n, c in sorted(por_sub.items(), key=lambda x: -x[1]["qtd"])],
        "tipos": [[t, n, round(valor_tipo[t])] for t, n in por_tipo.most_common()],
        "ufs": sorted(([u, d["qtd"], round(d["valor"])] for u, d in por_uf.items()), key=lambda x: -x[1]),
        "esferas": por_esfera.most_common(),
        "modalidades": por_mod.most_common(),
        "prazo_por_modalidade": {m: resumo(v) for m, v in prazo_mod.items()},
        "por_mes": sorted(por_mes.items()),
        "por_dia_semana": [por_semana.get(i, 0) for i in range(1, 8)],
        "plataformas": plataformas.most_common(15),
        "compradores": compradores.most_common(15),
        "fornecedores": sorted(([ni, nome, d["qtd"], round(d["valor"]), len(d["ufs"]), d["cats"].most_common(1)[0][0]]
                                for (ni, nome), d in forn.items()), key=lambda x: -x[3])[:25],
        "abertos": sorted(abertos, key=lambda x: x["encerramento"] or "")[:80],
    }


def _meses_completos(con):
    meses = sorted({r[0][:6] for r in con.execute("SELECT DISTINCT dia FROM coleta")})
    return [f"{m[:4]}-{m[4:]}" for m in meses if mes_completo(con, int(m[:4]), int(m[4:]))]


def metricas():
    con = abrir()
    con.row_factory = sqlite3.Row
    eds = con.execute("SELECT * FROM contratacao").fetchall()
    cts = con.execute("SELECT * FROM contrato").fetchall()
    log = con.execute("SELECT endpoint, MIN(dia) a, MAX(dia) b, SUM(registros) n FROM coleta GROUP BY endpoint").fetchall()
    hoje = dt.datetime.now()
    comp = [e for e in eds if e["modalidade_id"] in COMPETITIVAS]
    comp_ids = {e["id"] for e in comp}
    saida = {
        "gerado_em": hoje.isoformat(timespec="minutes"),
        "periodo": {r["endpoint"]: {"de": r["a"], "ate": r["b"], "registros": r["n"]} for r in log},
        "meses_completos": _meses_completos(con),
        "visoes": {
            "todas": _agregar(eds, cts, hoje),
            # contratos de editais competitivos, quando dá para ligar ao edital
            "competitivas": _agregar(comp, [k for k in cts if k["id_compra"] in comp_ids], hoje),
        },
    }
    abertos = {r[0] for r in con.execute("SELECT id_compra FROM item_coleta")}
    if abertos:
        cat_de = {e["id"]: categoria(f"{e['objeto'] or ''} {e['info'] or ''}") for e in eds if e["id"] in abertos}
        gr_ed = {e["id"]: grupo_agro(f"{e['objeto'] or ''} {e['info'] or ''}") for e in eds if e["id"] in abertos}
        vet = {e["id"] for e in eds if e["id"] in abertos and "veterinar" in norm(f"{e['objeto'] or ''} {e['info'] or ''}")}
        for nome, por_cat in _produtos_todos(con, cat_de, comp_ids, vet, gr_ed).items():
            saida["visoes"][nome]["produtos"] = dict(sorted(por_cat.items(), key=lambda x: (x[0] in CAT_SERVICO, -x[1]["editais_abertos"])))  # produtos primeiro
    dest = os.path.join(AQUI, "metricas.json")
    with open(dest, "w", encoding="utf-8") as fh:
        json.dump(saida, fh, ensure_ascii=False, indent=1)
    print(f"metricas.json: {len(eds)} editais ({len(comp)} com disputa), {len(cts)} contratos")
    return saida


# ---------------------------------------------------------------- itens (detalhe por produto)

ITENS_URL = "https://pncp.gov.br/api/pncp/v1/orgaos/{cnpj}/compras/{ano}/{seq}/itens"


def _baixar_itens(id_):
    m = re.match(r"(\d+)-\d+-(\d+)/(\d+)", id_ or "")
    if not m:
        return id_, None
    cnpj, seq, ano = m.groups()
    url = ITENS_URL.format(cnpj=cnpj, ano=ano, seq=int(seq))
    itens, pag = [], 1
    try:
        while True:
            d = get_json(url, {"pagina": pag, "tamanhoPagina": 500}, tentativas=3)  # um edital lento não segura o lote
            lote = d if isinstance(d, list) else d.get("data", [])
            itens += lote
            if len(lote) < 500:
                break
            pag += 1
    except urllib.error.HTTPError as e:
        print(f"  {id_}: HTTP {e.code}, pulando", file=sys.stderr, flush=True)
    except Exception as e:  # falha de rede depois das tentativas: fica para a próxima execução
        print(f"  {id_}: {e!r}, fica para depois", file=sys.stderr, flush=True)
        return id_, None
    return id_, itens


def coletar_itens(categorias, limite_horas=None, so_disputa=False, threads=1):
    """Baixa os itens dos editais das categorias pedidas (uma chamada por edital). Retomável.
    categorias é uma lista em ordem de prioridade; vazia ou None = todas."""
    from concurrent.futures import ThreadPoolExecutor
    con = abrir()
    feitos = {r[0] for r in con.execute("SELECT id_compra FROM item_coleta")}
    ordem = {c: n for n, c in enumerate(categorias or [])}
    alvo = []
    for id_, obj, info, mod in con.execute("SELECT id, objeto, info, modalidade_id FROM contratacao "
                                          "ORDER BY data_publicacao DESC"):
        if id_ in feitos or (so_disputa and mod not in COMPETITIVAS):
            continue
        c = categoria(f"{obj or ''} {info or ''}")
        if categorias and c not in ordem:
            continue
        alvo.append((ordem.get(c, 0), id_))
    alvo = [i for _, i in sorted(alvo, key=lambda x: x[0])]
    print(f"{len(alvo)} editais para abrir ({len(feitos)} já abertos), {threads} threads", flush=True)
    fim = time.time() + limite_horas * 3600 if limite_horas else None
    with ThreadPoolExecutor(max_workers=threads) as ex:
        for ini in range(0, len(alvo), 200):  # em blocos, para checar o tempo e gravar aos poucos
            if fim and time.time() > fim:
                print("tempo esgotado; continua na próxima execução", flush=True)
                break
            for id_, itens in ex.map(_baixar_itens, alvo[ini:ini + 200]):
                if itens is None:
                    continue
                con.executemany("INSERT OR REPLACE INTO item VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [(
                    id_, i.get("numeroItem"), i.get("descricao"), i.get("materialOuServico"), i.get("ncmNbsCodigo"),
                    i.get("ncmNbsDescricao"), i.get("quantidade"), i.get("unidadeMedida"),
                    i.get("valorUnitarioEstimado"), i.get("valorTotal"), i.get("situacaoCompraItemNome"),
                    i.get("tipoBeneficioNome")) for i in itens])
                con.execute("INSERT OR REPLACE INTO item_coleta VALUES (?,?,?)",
                            (id_, len(itens), dt.datetime.now().isoformat(timespec="seconds")))
            con.commit()
            print(f"{min(ini + 200, len(alvo))}/{len(alvo)} editais abertos", flush=True)


# Grupos de produto dentro de agropecuária, olhando o texto de cada item (não o do edital).
GRUPOS_AGRO = [
    ("Máquinas e implementos", ["trator", " grade ", " arado", "plantadeira", "semeadora", "distribuidor de calcario",
                                "distribuidor de adubo", "ensiladeira", "carreta agricola", "rocadeira", "rocadeira",
                                "motocultivador", "pulverizador", "atomizador", "colheitadeira", "subsolador",
                                "encanteirador", "triturador", "motosserra", "motopoda"]),
    ("Serviços agropecuários", ["hora maquina", "horas maquina", "mecanizacao", " aracao", "gradagem",
                                "inseminacao", "assistencia tecnica rural", "castracao", "servico veterinario",
                                "servicos veterinarios", " plantio", "roçada"]),
    ("Defensivos", ["herbicida", "inseticida", "fungicida", "formicida", "glifosato", "defensivo", "acaricida",
                    "cupinicida", "isca formicida", "larvicida", "carrapaticida", "raticida"]),
    ("Adubos, corretivos e substratos", ["adubo", "fertiliz", "calcario", "substrato", "ureia", " npk ",
                                         "superfosfato", "cloreto de potassio", "esterco", "humus", "gesso agricola",
                                         "organomineral", "composto organico", "terra vegetal", "torta de"]),
    ("Sementes e grãos", ["semente", "sementes", " milho ", " feijao ", " soja ", " sorgo ", " capim ", " arroz "]),
    ("Ração e nutrição animal", [" racao", " racoes", "sal mineral", "suplemento mineral", "nucleo mineral", " feno ",
                                 "silagem", "farelo", "milho moido", "milho triturado", "alimento para caes",
                                 "alimento para gatos", "petisco"]),
    ("Medicamentos e vacinas veterinárias", ["veterinar", "vacina", "vermifug", "antiparasit", "ivermectina",
                                             "para caes", "para gatos", " caes ", " gatos ", " bovin", " equin", " suin",
                                             " ovin", " caprin", " aves ", "aftosa", "brucel", "antirrabic",
                                             "oxitetraciclina", "imidocarb", " pet "]),
    ("Mudas, plantas e paisagismo", [" muda ", " mudas", " grama ", "arvore", " planta ", " plantas", "palmeira",
                                     "ornamental", " flor ", " flores ", "forracao", "arbusto", "jardim"]),
    ("Ferramentas, irrigação e cercas", ["enxada", "enxadao", "foice", " facao", " pa ", "rastelo", "ancinho",
                                         "tesoura de poda", "tesoura poda", "carrinho de mao", "arame", "mangueira",
                                         "irrigac", "aspersor", "gotejador", "mourao", "palanque", " cerca ", " tela ",
                                         "sombrite", "estufa", " lona "]),
]
# Grupos de produto dentro de material de construção. A ordem importa: o primeiro que casar leva o item.
GRUPOS_CONSTR = [
    ("Tintas e acabamento", ["rolo de la", "rolo de pintura", "rolo para pintura", "rolo de espuma", "trincha",
                             "pincel"]),  # antes de fios: "rolo de lã" às vezes cita "fios"
    ("Ferramentas", ["cabo de enxada", "cabo para enxada", "cabo de vassoura", "cabo de madeira", "cabo para pa",
                     "cabo de martelo", "enxada", "martelo", " pa ", "picareta", "alavanca", "trena", "nivel de",
                     "colher de pedreiro", "desempenadeira", "serrote", "alicate", "chave de fenda", "chave phillips",
                     "chave inglesa", "furadeira", "esmerilhadeira", "serra ", "disco de corte", "broca",
                     "carrinho de mao", "escada", "ferramenta", "marreta", "talhadeira", "prumo", "linha de pedreiro"]),
    ("Fios e cabos elétricos", [" fio ", " fios ", "cabo flex", "cabo eletric", "cabo pp", "cabo de cobre",
                                "cabo paralelo", "cabo multiplex", "cabo de rede", "cabo coaxial", "cabo unipolar",
                                "cabo bipolar", "cabo tripolar", "cabo de aluminio", " cabo ", "cordoalha"]),
    ("Material elétrico e iluminação", ["disjuntor", "lampada", "tomada", "interruptor", "eletroduto", "quadro de",
                                        "reator", "luminaria", "refletor", "fita isolante", "conector", "plugue",
                                        "extensao", "soquete", " rele ", "fotocelula", " led ", "eletric",
                                        "dps ", "haste de aterramento", "terminal", "canaleta", "condulete",
                                        "caixa de luz", "caixa 4x2", "projetor", "poste", "braco de iluminacao"]),
    ("Hidráulica", ["tubo", " cano", "conexao", "joelho", "registro", "torneira", "valvula", "caixa d agua",
                    "caixa dagua", "caixa de agua", "sifao", " luva ", " pvc", "vaso sanitario", "bacia sanitaria",
                    " pia ", "lavatorio", "chuveiro", "ducha", "boia", "adaptador", " te ", "curva", "flexivel",
                    "engate", "veda rosca", "fita veda", "cola pvc", "adesivo plastico", "ralo", "caixa sifonada",
                    "hidraul", "esgoto", "manilha", "hidrometro", "mangueira"]),
    ("Cimento, areia, pedra e blocos", ["cimento", "areia", "brita", " pedra", "concreto", "argamassa", " cal ",
                                        "bloco", "tijolo", "rejunte", "massa pronta", "pedrisco", "po de pedra",
                                        "aterro", "saibro", "cascalho", "laje", "graute"]),
    ("Asfalto e pavimentação", ["asfalt", "cbuq", "emulsao", "paralelepipedo", "meio fio", "bloquete",
                                "intertravado", "pre misturado", "pmf", "lama asfaltica", "piso de concreto",
                                "guia de concreto", "sarjeta"]),
    ("Tintas e acabamento", ["tinta", "verniz", "massa corrida", "massa acrilica", "selador", "lixa", "pincel",
                             " rolo ", "textura", "solvente", "thinner", "aguarras", "esmalte", "fundo preparador",
                             "impermeabiliz", "piso ceramico", "ceramica", "porcelanato", "azulejo", "rodape",
                             "revestimento", "gesso", "forro", "silicone", "manta"]),
    ("Madeira e telhado", ["madeira", "tabua", "caibro", " ripa", " viga", "telha", "compensado", "sarrafo",
                           "pontalete", "cumeeira", "calha", "rufo", "pranchao", "eucalipto", "mdf", "osb"]),
    ("Ferragens e metais", ["prego", "parafuso", "bucha", "arame", "vergalhao", " ferro", " aco ", "cadeado",
                            "fechadura", "dobradica", "porca", "arruela", "tela ", "grampo", "abracadeira",
                            "chapa", "cantoneira", "metalon", "perfil", "solda", "eletrodo", "trinco", "ferrolho",
                            "macaneta", "tarugo", "rebite"]),
    ("Portas, janelas e vidros", ["porta", "janela", "vidro", "esquadria", "basculante", "portao", "box "]),
]
GRUPOS_POR_CAT = {"Agro e veterinária": GRUPOS_AGRO, "Material de construção e manutenção predial": GRUPOS_CONSTR}
_PARA = re.compile(r"[,:;(<]|\s[-–/]|[-–/]\s| \d")
# palavras de ficha de catálogo ("Adubo químico aspecto físico: ...") que encerram o nome do produto
_ATRIB = {"aspecto", "caracteristicas", "aplicacao", "ingredientes", "concentracao", "composicao", "material",
          "tipo", "modelo", "dimensoes", "cor", "apresentacao", "finalidade", "uso", "especificacao", "formato",
          "capacidade", "peso", "embalagem", "marca", "referencia", "contendo", "medindo", "medida"}
_GENERICO = {"instalacao", "contratacao", "prestacao", "servico", "servicos", "lote", "item", "itens", "execucao",
             "mao", "manutencao", "reforma", "registro de precos", "aquisicao", "material", "materiais", "kit",
             "conforme", "proposta", "este", "esta", "produto", "objeto", "grupo", "valor", "contratacao", "itens"}
_FIM = {"de", "da", "do", "das", "dos", "com", "para", "em", "e", "tipo", "p", "c", "a", "o"}


def grupo_agro(texto, grupos=GRUPOS_AGRO):
    t = norm(texto)
    for nome, termos in grupos:
        if any(x in t for x in termos):
            return nome
    return None


_DOSE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|ml|ui|g)\b(?:\s*/\s*(ml|g|dose))?")


def produto(descricao, cat=None):
    """Nome curto do produto: o começo da descrição, até a primeira vírgula, número ou especificação."""
    d = re.sub(r"<[^>]+>", " ", descricao or "")
    d = re.sub(r"^\s*[\d.\-]+\s*[-–]?\s*", "", d)  # tira códigos no começo ("8402.40493-")
    base = _PARA.split(d, 1)[0]
    orig = [w for w in re.split(r"[^\w]+", base.lower()) if w and not w.isdigit()]
    p = [(norm(w).strip(), w) for w in orig]
    while p and p[0][0] in ("aquisicao", "fornecimento", "compra", "de", "da", "do", "e"):
        p = p[1:]
    for n, (w, _) in enumerate(p[1:], 1):
        if w in _ATRIB:
            p = p[:n]
            break
    h = len(p) // 2
    if h and len(p) % 2 == 0 and [a for a, _ in p[:h]] == [a for a, _ in p[h:]]:
        p = p[:h]  # "Fertilizante natural fertilizante natural"
    p = p[:4]
    while p and p[-1][0] in _FIM:
        p = p[:-1]
    if not p:
        return "(sem descrição)", "(sem descrição)"
    k, nome = " ".join(a for a, _ in p), " ".join(b for _, b in p).capitalize()
    if cat == "Medicamentos e material hospitalar":
        b = _DOSE.search(d.lower())  # "Dipirona 500 mg" e "Dipirona 1 g" são produtos diferentes
        if b and b.start() < 80:
            dose = re.sub(r",0+$", "", b.group(1).replace(".", ",")) + " " + b.group(2) + (f"/{b.group(3)}" if b.group(3) else "")
            k, nome = f"{k} {dose}", f"{nome} {dose}"
    if p[0][0] in ("fio", "fios", "cabo", "cabos"):
        # em fio e cabo a bitola é o produto: "Fio flexível 2,5 mm"
        b = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:mm2|mm²|mm\s*2|mm)", d.lower())
        if b:
            bit = re.sub(r",0+$", "", b.group(1).replace(".", ","))
            k, nome = f"{k} {bit}mm", f"{nome} {bit} mm²"
    return k, nome


# Categorias em que serviço é o próprio produto (nas outras, item de serviço fica de fora do ranking).
CAT_SERVICO = {"Obras e serviços de engenharia", "Concessões e PPPs", "Locação de veículos e transporte",
               "Eventos, shows e publicidade", "Resíduos e meio ambiente", "Serviços de saúde",
               "Mão de obra, limpeza e vigilância", "Consultoria, assessoria e capacitação", "Seguros, bancos e taxas",
               "Energia e utilidades", "Locação de imóveis", "Software e sistemas", "Outros"}


def _novo_acum():
    return {"n_itens": 0, "editais": set(),
            "grupos": defaultdict(lambda: {"itens": 0, "editais": set(), "valor": 0.0}),
            "prods": defaultdict(lambda: {"itens": 0, "editais": set(), "valor": 0.0, "unid": Counter(),
                                          "qtd": Counter(), "precos": defaultdict(list), "ufs": Counter(),
                                          "grupo": Counter(), "nome": Counter(), "ed_mes": defaultdict(set)})}


def _produtos_todos(con, cat_de, comp_ids, vet_ids=(), ed_grupo=None):
    """Uma passada pelos itens já baixados. Devolve {visão: {categoria: grupos e produtos mais pedidos}}."""
    uf, mes = {}, {}
    for i, u, d in con.execute("SELECT id, uf, data_publicacao FROM contratacao"):
        uf[i], mes[i] = u, (d or "")[:7]
    ac = {"todas": defaultdict(_novo_acum), "competitivas": defaultdict(_novo_acum)}
    for id_c, desc, ms, q, un, vu, vt in con.execute(
            "SELECT id_compra, descricao, material_servico, quantidade, unidade, valor_unitario, valor_total FROM item"):
        cat = cat_de.get(id_c)
        if cat is None:
            continue
        visoes = ("todas", "competitivas") if id_c in comp_ids else ("todas",)
        for v in visoes:
            ac[v][cat]["n_itens"] += 1
            ac[v][cat]["editais"].add(id_c)
        agro = cat == "Agro e veterinária"
        if cat in GRUPOS_POR_CAT:
            g = grupo_agro(desc, GRUPOS_POR_CAT[cat])
        else:
            ci = categoria(desc or "")
            g = cat if ci in (cat, "Outros") else None  # item de outra natureza no mesmo edital fica de fora
        if agro and g is None and id_c in vet_ids and categoria(desc or "") in ("Medicamentos e material hospitalar", "Outros"):
            g = "Medicamentos e vacinas veterinárias"  # remédio sem palavra de animal, em edital veterinário
        if agro and g is None and ed_grupo and ed_grupo.get(id_c) and categoria(desc or "") == "Outros":
            g = ed_grupo[id_c]  # ex.: "Pitangueira" num edital de mudas
        if g is None:
            continue
        k, nome = produto(desc, cat)
        if not agro and (k == "(sem descrição)" or not k.split() or k.split()[0] in _GENERICO or (ms == "S" and cat not in CAT_SERVICO)):
            continue  # serviço numa categoria de produto, "lote 1", "item 3"
        vt = vt if vt and 0 < vt < 1e8 else 0
        u = norm(un).strip() or "?"
        for v in visoes:
            a = ac[v][cat]
            gg = a["grupos"][g]
            gg["itens"] += 1
            gg["editais"].add(id_c)
            gg["valor"] += vt
            pp = a["prods"][k]
            pp["nome"][nome] += 1
            pp["itens"] += 1
            pp["editais"].add(id_c)
            pp["valor"] += vt
            pp["unid"][u] += 1
            if q and q <= 1e6 and not (vu and q * vu > 1e8):  # quantidade digitada errada fica de fora da soma
                pp["qtd"][u] += q
            if vu and vu > 0:
                pp["precos"][u].append(vu)
            pp["ufs"][uf.get(id_c) or "?"] += 1
            pp["grupo"][g] += 1
            pp["ed_mes"][mes.get(id_c, "")].add(id_c)
    saida = {}
    for v, cats in ac.items():
        for cat, a in cats.items():
            if not a["grupos"] or len(a["editais"]) < 20:
                continue  # poucos editais: o ranking não diz nada
            top = []
            for pp in a["prods"].values():
                u = pp["unid"].most_common(1)[0][0]
                top.append({"produto": pp["nome"].most_common(1)[0][0], "grupo": pp["grupo"].most_common(1)[0][0],
                            "editais": len(pp["editais"]), "itens": pp["itens"], "unidade": u,
                            "quantidade": round(pp["qtd"][u]), "preco_mediano": _pct(pp["precos"][u], .5, 2),
                            "valor_total": round(pp["valor"]), "top_ufs": pp["ufs"].most_common(3),
                            "por_mes": {m: len(e) for m, e in sorted(pp["ed_mes"].items()) if m}})
            top.sort(key=lambda x: (-x["editais"], -x["valor_total"]))
            saida.setdefault(v, {})[cat] = {
                "editais_abertos": len(a["editais"]), "itens": a["n_itens"],
                "editais_por_mes": dict(sorted(Counter(mes.get(i, "") for i in a["editais"]).items())),
                "itens_do_ramo": sum(g["itens"] for g in a["grupos"].values()),
                "grupos": sorted(([n, g["itens"], len(g["editais"]), round(g["valor"])]
                                  for n, g in a["grupos"].items()), key=lambda x: -x[2]),
                "top": top[:80]}
    return saida


# ---------------------------------------------------------------- painel


def painel():
    with open(os.path.join(AQUI, "metricas.json"), encoding="utf-8") as fh:
        m = json.load(fh)
    with open(os.path.join(AQUI, "painel_modelo.html"), encoding="utf-8") as fh:
        html = fh.read()
    dados = json.dumps(m, ensure_ascii=False).replace("</", "<\\/")
    with open(os.path.join(AQUI, "painel.html"), "w", encoding="utf-8") as fh:
        fh.write(html.replace("/*__DADOS__*/null", dados))
    print("painel.html gerado")


# ---------------------------------------------------------------- carga retroativa


def dias_do_mes(ano, mes):
    """Dias do mês até ontem (o mês corrente entra só com os dias já passados)."""
    d = dt.date(ano, mes, 1)
    ontem = dt.date.today() - dt.timedelta(days=1)
    while d.month == mes and d <= ontem:
        yield d
        d += dt.timedelta(days=1)


def mes_completo(con, ano, mes):
    for d in dias_do_mes(ano, mes):
        k = d.strftime("%Y%m%d")
        n = con.execute("SELECT COUNT(*) FROM coleta WHERE dia=? AND endpoint='publicacao'", (k,)).fetchone()[0]
        c = con.execute("SELECT 1 FROM coleta WHERE dia=? AND endpoint='contratos'", (k,)).fetchone()
        if n < len(MODALIDADES) or not c:
            return False
    return True


def situacao(ate="2026-01"):
    """Diz se o histórico desde `ate` está completo (dias e itens dos editais com disputa)."""
    con = abrir()
    hoje = dt.date.today()
    ano, mes = hoje.year, hoje.month
    ate_ano, ate_mes = map(int, ate.split("-"))
    faltam = []
    while (ano, mes) >= (ate_ano, ate_mes):
        if not mes_completo(con, ano, mes):
            faltam.append(f"{ano}-{mes:02d}")
        ano, mes = (ano, mes - 1) if mes > 1 else (ano - 1, 12)
    feitos = {r[0] for r in con.execute("SELECT id_compra FROM item_coleta")}
    sem_itens = sum(1 for id_, mod in con.execute("SELECT id, modalidade_id FROM contratacao")
                    if mod in COMPETITIVAS and id_ not in feitos)
    print(f"meses incompletos: {', '.join(faltam) or 'nenhum'}; editais com disputa sem itens: {sem_itens}")
    # alguns editais nunca têm lista de itens no PNCP; uma sobra pequena conta como completo
    print("historico completo" if not faltam and sem_itens < 500 else "historico pendente")


def retroativo(ate, max_horas, de=None):
    """Carrega mês a mês, do mês corrente (até ontem) para trás, até o mês `ate` (AAAA-MM).

    Atualiza métricas e painel ao fechar cada mês. Para sozinho ao passar de `max_horas`
    e continua de onde parou na próxima execução."""
    con = abrir()
    limite = time.time() + max_horas * 3600
    hoje = dt.date.today()
    ano, mes = hoje.year, hoje.month
    if de:
        ano, mes = map(int, de.split("-"))
    ate_ano, ate_mes = map(int, ate.split("-"))
    while (ano, mes) >= (ate_ano, ate_mes):
        if not mes_completo(con, ano, mes):
            print(f"== {ano}-{mes:02d}")
            falhas = 0
            for d in sorted(dias_do_mes(ano, mes), reverse=True):
                if time.time() > limite:
                    print("tempo esgotado; continua na próxima execução")
                    return False
                try:
                    coletar_dia(con, d)
                    falhas = 0
                except Exception as e:  # PNCP instável: o dia fica incompleto e volta na próxima execução
                    con.rollback()
                    falhas += 1
                    print(f"{d}: {e!r}; fica para a próxima execução", file=sys.stderr, flush=True)
                    if falhas >= 3:
                        # PNCP fora do ar: em vez de encerrar a carga, espera 10 min e segue até o limite de tempo.
                        print("três dias seguidos com erro; esperando 10 min antes de seguir", flush=True)
                        time.sleep(600)
                        falhas = 0
                    else:
                        time.sleep(60)
            try:
                metricas()
                painel()
            except Exception as e:  # o painel não pode parar a carga do histórico
                print(f"métricas/painel falharam: {e!r}", file=sys.stderr, flush=True)
        ano, mes = (ano, mes - 1) if mes > 1 else (ano - 1, 12)
    print("histórico completo")
    return True


# ---------------------------------------------------------------- CLI


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("coletar")
    c.add_argument("--de", required=True)
    c.add_argument("--ate", required=True)
    c.add_argument("--so-software", action="store_true", help="guardar só o que parece software (banco menor)")
    it = sub.add_parser("itens", help="abre os itens dos editais de algumas categorias")
    it.add_argument("--categoria", action="append", help="repita para várias, em ordem de prioridade; sem ela, todas")
    it.add_argument("--max-horas", type=float)
    it.add_argument("--so-disputa", action="store_true", help="só editais com disputa (pregão, concorrência etc.)")
    it.add_argument("--threads", type=int, default=1, help="pedidos em paralelo (o intervalo continua valendo)")
    sub.add_parser("metricas")
    sub.add_parser("painel")
    sub.add_parser("diario")
    sub.add_parser("situacao", help="diz se o histórico de 2026 já está completo")
    r = sub.add_parser("retroativo")
    r.add_argument("--ate", default="2026-01", help="mês mais antigo a carregar (AAAA-MM)")
    r.add_argument("--max-horas", type=float, default=5.0)
    r.add_argument("--de", help="mês mais recente a carregar (AAAA-MM); padrão: o mês corrente, até ontem")
    a = ap.parse_args()

    if a.cmd == "situacao":
        situacao()
        return
    if a.cmd == "retroativo":
        retroativo(a.ate, a.max_horas, a.de)
        return
    if a.cmd == "itens":
        coletar_itens(a.categoria, a.max_horas, a.so_disputa, a.threads)
        return

    if a.cmd in ("coletar", "diario"):
        con = abrir()
        if a.cmd == "diario":
            ini = fim = dt.date.today() - dt.timedelta(days=1)
            so_sw = False
        else:
            ini, fim, so_sw = dt.date.fromisoformat(a.de), dt.date.fromisoformat(a.ate), a.so_software
        d = ini
        while d <= fim:
            coletar_dia(con, d, so_software=so_sw)
            d += dt.timedelta(days=1)
    if a.cmd in ("metricas", "diario"):
        metricas()
    if a.cmd in ("painel", "diario"):
        painel()


if __name__ == "__main__":
    main()
