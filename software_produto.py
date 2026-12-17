"""Software que se repete entre órgãos: demandas que muitos compradores pedem quase do mesmo jeito.

Lê o banco do pncp_intel.py (editais e contratos), separa o que é software, encaixa cada edital
numa solução específica (ex.: ponto eletrônico, diário oficial, gestão escolar) e mede, por solução:
quantos órgãos e municípios pedem, em quantos estados, valor típico, quanto é locação/assinatura,
quanto tem disputa e quão concentrados estão os fornecedores que assinam os contratos.

Uso:  python3 software_produto.py            # gera software_produto.json e software_produto.html
"""
import calendar
import collections
import datetime as dt
import json
import os
import re
import sqlite3
import statistics

import pncp_intel as P

AQUI = os.path.dirname(os.path.abspath(__file__))

# Famílias que não são produto próprio (revenda, serviço ou infraestrutura). Aparecem à parte.
NAO_PRODUTO = {"Licenças de terceiros", "Serviço de TI", "Infraestrutura", "Capacitação", "Certificado digital",
               "Serviço com sistema"}

# (solução, família, termos que indicam, termos que tiram). A primeira que casar vence.
SOLUCOES = [
    # Fora do escopo de produto, decididos primeiro para não poluir as soluções.
    ("Cursos e capacitação em TI e IA", "Capacitação",
     [" curso ", " cursos ", "capacitacao em", "treinamento em inteligencia", "oficina de", "palestra",
      "carga horaria", "ministrar", "inscricao de servidor", "inscricao de servidores", "inscricoes"], []),
    ("Certificado digital (emissão)", "Certificado digital",
     ["certificado digital", "certificados digitais", "certificacao digital", "icp brasil"],
     ["assinatura eletronica de documentos", "plataforma de assinatura"]),
    ("Impressão, cópia e digitalização (outsourcing)", "Serviço com sistema",
     ["impressao", "impressoras", "multifuncionais", "reprografia", "copias", "outsourcing de impressao"],
     ["diario oficial"]),
    ("Frota com cartão de abastecimento ou manutenção (administradora)", "Serviço com sistema",
     ["rede credenciada", "cartao combustivel", "cartao magnetico", "cartoes magneticos", "cartao microprocessado",
      "abastecimento de combustivel", "abastecimento de veiculos", "fornecimento de combustiveis",
      "intermediacao", "administracao e gerenciamento"], []),
    ("Microsoft, Google e pacotes de escritório", "Licenças de terceiros",
     ["microsoft", "office 365", "windows", "google workspace", "m365", "sharepoint"], []),
    ("Adobe, Canva, CAD e criação", "Licenças de terceiros",
     ["adobe", "creative cloud", "canva", "autocad", "autodesk", "zwcad", "sketchup", "corel", "revit",
      "photoshop", "illustrator", "magnific", "envato", "freepik", "capcut", "banco de imagens"], []),
    ("Antivírus, firewall e segurança", "Licenças de terceiros",
     ["antivirus", "firewall", "kaspersky", "sophos", "fortinet", "fortigate", "eset", "bitdefender",
      "endpoint", "protecao digital para estacoes", "ciberseguranca", "ciber seguranca", "seguranca da informacao",
      " soc ", "pentest", "gestao de vulnerabilidades", "siem"], []),
    ("Outras licenças de fabricante (Oracle, VMware, ArcGIS etc.)", "Licenças de terceiros",
     ["oracle", "vmware", "veeam", "red hat", "arcgis", "esri", "totvs", "sap ", "salesforce", "zoom",
      "chatgpt", "openai", "gemini", "copilot", "matlab", "spss", "stata", "minitab", "sei ", "abnt",
      "economatica", "bloomberg", "solidworks", "ansys", "tableau", "qlik", "power bi", "cype", "altoqi",
      "eberick", "qibuilder", "pl sql", "memorial 8", "deteccao de plagio", "normas tecnicas"], []),
    # Saúde
    ("Telemedicina e laudos a distância", "Saúde",
     ["telemedicina", "teleconsulta", "telessaude", "tele saude", "telerradiologia", "telecardiologia",
      "laudos a distancia", "laudo a distancia", "laudos de eletrocardiograma", "emissao de laudos"], []),
    ("Regulação, agendamento e marcação na saúde", "Saúde",
     ["regulacao", "central de marcacao", "agendamento de consultas", "agendamento de exames",
      "marcacao de consultas", "tratamento fora de domicilio", " tfd ", "transporte sanitario"], []),
    ("Gestão hospitalar e de pronto atendimento", "Saúde",
     ["gestao hospitalar", "sistema hospitalar", "hospital", "pronto atendimento", " upa ", "pronto socorro",
      "faturamento hospitalar", "centro cirurgico"], []),
    ("Farmácia e assistência farmacêutica", "Saúde",
     ["assistencia farmaceutica", "farmacia", "dispensacao de medicamentos", "estoque de medicamentos",
      "controle de medicamentos"], []),
    ("Laboratório (LIS)", "Saúde",
     ["laboratorial", "laboratorio de analises", "sistema de laboratorio", "interfaceamento"], []),
    ("Vigilância em saúde e endemias", "Saúde",
     ["vigilancia sanitaria", "vigilancia epidemiologica", "vigilancia em saude", "endemias", "zoonoses",
      "arboviroses", "dengue"], []),
    ("Prontuário eletrônico e gestão da atenção básica", "Saúde",
     ["prontuario", "e sus", "esus", "atencao basica", "atencao primaria", "gestao da saude",
      "gestao em saude", "gestao de saude", "saude publica", "secretaria de saude", "secretaria municipal de saude",
      "unidades basicas", " ubs ", "agentes comunitarios", "saude da familia", "sistema de saude", "fundo municipal de saude"],
     []),

    # Educação
    ("Alimentação e merenda escolar", "Educação",
     ["merenda", "alimentacao escolar", "nutricao escolar", "cardapio escolar"], []),
    ("Transporte escolar (rotas e rastreamento)", "Educação",
     ["transporte escolar"], []),
    ("Plataforma de conteúdo e aprendizagem", "Educação",
     ["plataforma educacional", "plataforma de aprendizagem", "plataforma adaptativa", "ensino adaptativo",
      "aprendizagem adaptativa", "conteudo digital", "conteudos digitais", "material didatico digital",
      "plataforma de ensino", "plataforma pedagogica", "reforco escolar", "avaliacao diagnostica",
      "avaliacoes diagnosticas", "simulados", "plataforma de leitura", "literacia", "alfabetizacao", "robotica",
      "programacao para alunos", "objetos de aprendizagem", "plataforma digital de ensino", "educacao financeira",
      "ingles", "lingua inglesa", "matematica"], []),
    ("Gestão escolar, matrícula e diário de classe", "Educação",
     ["gestao escolar", "secretaria escolar", "matricula", "diario de classe", "diario eletronico",
      "diario escolar", "gestao educacional", "gestao da educacao", "rede municipal de ensino", "rede de ensino",
      "secretaria de educacao", "secretaria municipal de educacao", "escolar", "educacional"], []),
    ("Biblioteca", "Educação", ["biblioteca", "acervo bibliografico"], []),

    # Atendimento ao cidadão
    ("Diário oficial eletrônico", "Comunicação e transparência",
     ["diario oficial", "imprensa oficial", "publicacoes oficiais", "publicacao de atos"], []),
    ("Portal da transparência, e-SIC e ouvidoria", "Comunicação e transparência",
     ["transparencia", "ouvidoria", " e sic ", " esic ", "acesso a informacao", "carta de servicos",
      "dados abertos"], []),
    ("Site institucional e portal", "Comunicação e transparência",
     ["sitio eletronico", "site institucional", "website", " site ", "portal institucional", "portal oficial",
      "portal da prefeitura", "portal da camara", "portal web", "hospedagem de site", "hospedagem do site",
      "hospedagem do portal", "hospedagem de portal"], []),
    ("Atendimento ao cidadão, WhatsApp e chatbot", "Comunicação e transparência",
     ["chatbot", "whatsapp", "multiatendimento", "omnichannel", "atendimento digital", "atendimento ao cidadao",
      "app do cidadao", "aplicativo do cidadao", "zeladoria", "solicitacoes do cidadao", "central 156", " 156 ",
      "disparo de mensagens", "envio de sms", "torpedo", "mensagens em massa", "comunicacao com o cidadao",
      "senhas", "gerenciamento de filas", "gestao de filas", "agendamento de servicos", "agendamento online"], []),

    # Gestão administrativa
    ("Pesquisa de preços e banco de preços", "Compras e contratos",
     ["pesquisa de precos", "banco de precos", "precos praticados", "cotacao de precos", "precos de referencia",
      "painel de precos", "mapa de precos"], []),
    ("Compras, licitações, contratos e PNCP", "Compras e contratos",
     ["compras e licitac", "licitacoes e contratos", "gestao de compras", "gestao de licitacoes",
      "fluxo de contratacoes", "contratacoes publicas", "pncp", "pregao eletronico proprio", "plataforma de pregao",
      "plataforma de licitacoes", "plataforma eletronica de licitacoes", "gestao de contratos", "gestao de atas",
      "planejamento das contratacoes", "plano de contratacoes", "etp ", "estudo tecnico preliminar",
      "termo de referencia digital", "fase interna"], []),
    ("Convênios, emendas e prestação de contas", "Compras e contratos",
     ["convenio", "convenios", "emendas parlamentares", "transferencias voluntarias", "transferegov",
      "prestacao de contas", "captacao de recursos"], []),
    ("Frota: gestão, rastreamento e telemetria", "Gestão administrativa",
     ["frota", "abastecimento de veiculos", "abastecimento de combustivel", "rede credenciada", "cartao combustivel",
      "manutencao veicular", "manutencao de veiculos", "rastreamento veicular", "rastreamento de veiculos",
      "telemetria", "monitoramento de veiculos"], []),
    ("Ponto eletrônico e controle de frequência", "Pessoas",
     ["ponto eletronico", "registro de ponto", "controle de ponto", "controle de frequencia",
      "registro eletronico de ponto", "relogio de ponto", "relogios de ponto", "ponto biometrico",
      "ponto por reconhecimento facial", "ponto digital"], []),
    ("Previdência própria (RPPS)", "Pessoas",
     ["previdencia", " rpps ", "instituto de previdencia", "regime proprio", "atuarial", "compensacao previdenciaria"], []),
    ("Folha de pagamento e RH", "Pessoas",
     ["folha de pagamento", "recursos humanos", "gestao de pessoas", "gestao de pessoal", "esocial",
      "consignado", "consignacoes", "margem consignavel", "avaliacao de desempenho", "concurso publico"], []),
    ("Saúde e segurança do trabalho", "Pessoas",
     ["seguranca do trabalho", "saude ocupacional", "medicina do trabalho", "pcmso", "pgr ", "s 2240", "s 2220"], []),
    ("Patrimônio e almoxarifado", "Gestão administrativa",
     ["patrimonio", "patrimonial", "almoxarifado", "controle de estoque", "gestao de estoque", "inventario de bens"], []),
    ("Protocolo, processo digital e GED", "Gestão administrativa",
     ["protocolo", "processo eletronico", "processos eletronicos", "processo administrativo eletronico",
      "processo digital", "tramitacao", " ged ", "gestao eletronica de documentos", "gestao documental",
      "gestao de documentos", "digitalizacao", "arquivo digital", "assinatura eletronica", "assinatura digital",
      "assinaturas eletronicas", "fluxo de documentos", "gestao de processos", "workflow"], []),
    ("Controle interno e auditoria", "Gestão administrativa",
     ["controle interno", "auditoria", "controladoria", "compliance", "integridade"], []),
    ("Jurídico e procuradoria", "Gestão administrativa",
     ["procuradoria", "processos judiciais", "acompanhamento processual", "gestao juridica", "publicacoes judiciais",
      "intimacoes", "precatorios", "recortes"], []),
    ("Contas de consumo (energia, água, telefone)", "Gestão administrativa",
     ["contas de energia", "faturas de energia", "gestao de energia", "consumo de energia", "faturas de consumo",
      "contas de consumo", "gestao de faturas", "contas de agua"], []),

    # Receita
    ("NFS-e e ISS", "Tributos e receita",
     ["nfs e", "nfse", "nota fiscal de servicos", "nota fiscal eletronica de servicos", "issqn", " iss ",
      "declaracao eletronica de servicos", " des if ", "simples nacional"], []),
    ("Dívida ativa, protesto e cobrança", "Tributos e receita",
     ["divida ativa", "protesto", "cobranca administrativa", "recuperacao de creditos", "execucao fiscal"], []),
    ("Cadastro imobiliário, IPTU e ITBI", "Tributos e receita",
     ["cadastro imobiliario", "iptu", "itbi", "planta generica", "cadastro territorial", "cadastro multifinalitario",
      "recadastramento imobiliario", "atualizacao cadastral"], []),
    ("Tributação e arrecadação (geral)", "Tributos e receita",
     ["tribut", "arrecadac", "fiscalizacao fazendaria", "receita municipal", "icms", "valor adicionado", " vaf ",
      "indice de participacao", "fpm"], []),

    # Cidade e território
    ("Geoprocessamento e mapeamento", "Cidade e território",
     ["geoprocessamento", "georreferenc", "aerofotogram", "mapeamento", "ortofoto", "drone", "levantamento aereo",
      "sig ", "webgis", "geoportal"], []),
    ("Obras, engenharia e fiscalização de obras", "Cidade e território",
     ["gestao de obras", "fiscalizacao de obras", "acompanhamento de obras", "orcamento de obras", "orcamentacao",
      "sinapi", "planilhas orcamentarias", "orcamentos de engenharia", "projetos de engenharia"], []),
    ("Meio ambiente e licenciamento ambiental", "Cidade e território",
     ["licenciamento ambiental", "meio ambiente", "ambiental", "car ", "residuos"], []),
    ("Trânsito e estacionamento rotativo", "Cidade e território",
     ["estacionamento rotativo", "zona azul", "transito", "multas", "infracoes", "talonario eletronico",
      "auto de infracao", "radar", "fiscalizacao eletronica"], []),
    ("Videomonitoramento, leitura de placas e controle de acesso", "Cidade e território",
     ["videomonitoramento", "video monitoramento", "cercamento eletronico", "leitura de placas", " lpr ", " ocr ",
      "reconhecimento facial", "controle de acesso", "cameras", "monitoramento por imagem", "botao do panico"], []),
    ("Cemitério e serviço funerário", "Cidade e território", ["cemiterio", "cemiterios", "funerari", "sepultamento"], []),
    ("Iluminação pública (gestão)", "Cidade e território", ["iluminacao publica"], []),

    # Social
    ("Assistência social (SUAS e CadÚnico)", "Assistência social",
     ["assistencia social", " suas ", "cadunico", "cad unico", "cadastro unico", " cras ", " creas ",
      "vigilancia socioassistencial", "beneficios eventuais", "programa social", "programas sociais", "bolsa familia"], []),
    ("Habitação", "Assistência social", ["habitacao", "habitacional", "regularizacao fundiaria", "reurb"], []),
    ("Conselho tutelar e direitos da criança", "Assistência social", ["conselho tutelar", " sipia "], []),

    # Legislativo
    ("Processo legislativo e votação (câmaras)", "Legislativo",
     ["processo legislativo", "votacao eletronica", "sessao plenaria", "sessoes plenarias", "painel de votacao",
      "legislativ", "camara municipal", "camara de vereadores", "plenario", "transmissao das sessoes"], []),

    # Gestão financeira e ERP
    ("Contabilidade pública, orçamento e tesouraria", "Gestão pública (ERP)",
     ["contabil", "contabilidade", "orcament", "tesouraria", " ppa ", " ldo ", " loa ", "siconfi", "siops", "siope",
      "execucao financeira", "financeiro"], []),
    ("Gestão pública integrada (ERP)", "Gestão pública (ERP)",
     ["gestao publica", "gestao municipal", "sistema integrado", "sistemas integrados", "solucao integrada",
      " erp ", "sistemas de gestao", "sistema de gestao", "gestao administrativa", "gestao governamental",
      "sistemas informatizados", "sistema informatizado", "locacao de sistemas", "locacao de software",
      "cessao de direito de uso", "cessao de uso", "licenca de uso de sistemas"], []),

    ("Fábrica de software e sustentação", "Serviço de TI",
     ["fabrica de software", "desenvolvimento de software", "pontos de funcao", "ponto de funcao", " ust ",
      "sustentacao de sistemas", "sustentacao de aplicacoes", "desenvolvimento e manutencao de sistemas",
      "servicos tecnicos especializados de ti", "desenvolvimento sob demanda"], []),
    ("Service desk, suporte e outsourcing de TI", "Serviço de TI",
     ["service desk", "help desk", "central de servicos", "outsourcing", "suporte tecnico a usuarios",
      "atendimento a usuarios de ti", "manutencao de rede", "infraestrutura de rede", "cabeamento"], []),

    ("Nuvem, hospedagem, data center e backup", "Infraestrutura",
     ["computacao em nuvem", "nuvem", "cloud", "hospedagem", "data center", "datacenter", "backup",
      "colocation", "servidor virtual", "servidores virtuais", "armazenamento de dados", "storage"],
     ["hospedagem de site", "hospedagem do site", "hospedagem do portal", "hospedagem de portal"]),
    # Dados
    ("BI, painéis e indicadores", "Dados e IA",
     ["business intelligence", " bi ", "paineis", "painel de indicadores", "indicadores de gestao", "dashboards",
      "analise de dados", "ciencia de dados", "big data", "inteligencia de dados"], []),
    ("Consulta a bases cadastrais", "Dados e IA",
     ["banco de dados cadastrais", "bases cadastrais", "consulta de dados", "consultas cadastrais", "batimento de dados",
      "localizacao de pessoas", "dados cadastrais"], []),
    ("Inteligência artificial (soluções)", "Dados e IA",
     ["inteligencia artificial", " ia ", "machine learning", "aprendizado de maquina", "generativa"], []),
]

# Indícios do modelo de cobrança.
LOCACAO = ["locacao", "licenca de uso", "licencas de uso", "licenciamento", "cessao de uso", "cessao de direito",
           "assinatura", "saas", "mensal", "anual", "mensalidade", "subscricao", "subscription"]


FORTE_CT = [x for x in P.FORTES if x not in ("aplicativo", "aplicativos", " app ", " nuvem ", " cloud ")] + [
    "locacao de sistema", "locacao de software", "licenciamento", "sistema de gestao", "plataforma online",
    "plataforma eletronica", "plataforma tecnologica", "plataforma de gestao", "plataforma integrada", "sistema de ponto",
    "ponto eletronico", "solucao integrada", "sistema integrado de gestao", "sistemas integrados de gestao"]
# Compras que não são de software mesmo citando "sistema" ou "plataforma".
NAO_SW = ["cesta basica", "cestas basicas", "generos alimenticios", "palcos", "praticaveis", "tendas",
          "equipamentos de impressao", "impressoras multifuncionais", "outsourcing de impressao", "impressao corporativa",
          "materiais de limpeza", "material de limpeza", "materiais de enfermagem", "banheiros quimicos", "seguro veicular",
          "radiocomunicacao", "videoconferencia logitech"]
SRP = re.compile(r"sistemas? (de )?registros? de precos?|\bsrp\b", re.I)


def e_sw(texto):
    """Mais estrito que pncp_intel.e_software: "sistema de registro de preços" não conta como sistema,
    e precisa de um termo forte de software (tira "sistema de radiocomunicação", "sistema integrado de infusão" etc.)."""
    t = SRP.sub(" ", P.norm(texto))
    if any(x in t for x in NAO_SW) and not any(x in t for x in ("software", "licenca de uso")):
        return False
    return P.e_software(t) and any(x in t for x in FORTE_CT)


def solucao(texto):
    t = P.norm(texto)
    for nome, fam, termos, tira in SOLUCOES:
        if any(x in t for x in termos) and not any(x in t for x in tira):
            return nome, fam
    return "Não classificado", "Não classificado"


def _med(v):
    return round(statistics.median(v), 2) if v else None


def gerar(db=P.DB, saida=AQUI, exemplos=4):
    con = sqlite3.connect(db)
    eds = con.execute("""select id, objeto, info, orgao_cnpj, orgao, esfera, uf, municipio, codigo_ibge,
                                modalidade_id, valor_estimado, valor_homologado, data_publicacao
                         from contratacao""").fetchall()
    meses = sorted({(e[12] or "")[:7] for e in eds if e[12]})
    sol = {}
    por = collections.defaultdict(lambda: {"eds": [], "orgaos": set(), "mun": set(), "ufs": set(),
                                           "esferas": collections.Counter(), "valores": [], "locacao": 0,
                                           "disputa": 0, "meses": collections.Counter(), "contratos": [],
                                           "forn": collections.Counter(), "forn_val": collections.Counter()})
    for e in eds:
        txt = f"{e[1] or ''} {(e[2] or '')[:400]}"
        if not e_sw(txt):
            continue
        nome, fam = solucao(txt)
        sol[e[0]] = nome
        d = por[nome]
        d["fam"] = fam
        d["eds"].append(e)
        d["orgaos"].add(e[3])
        if e[8]:
            d["mun"].add(e[8])
        d["ufs"].add(e[6])
        d["esferas"][e[5]] += 1
        if e[10] and e[10] > 0:
            d["valores"].append(e[10])
        if any(x in P.norm(txt) for x in LOCACAO):
            d["locacao"] += 1
        if e[9] in P.COMPETITIVAS:
            d["disputa"] += 1
        d["meses"][(e[12] or "")[:7]] += 1
    # Contratos: pelo edital de origem quando ele está no banco; senão, pelo próprio objeto do contrato.
    for ct in con.execute("select id_compra, objeto, fornecedor_ni, fornecedor, valor_global, orgao_cnpj from contrato"):
        if not e_sw(ct[1] or ""):   # o contrato em si tem de ser de software (um edital pode ter lotes de outras coisas)
            continue
        nome = sol.get(ct[0])
        if nome is None:
            nome, fam = solucao(ct[1] or "")
            if nome not in por:
                continue
        d = por[nome]
        forn = (ct[3] or "").strip().upper()
        if not forn:
            continue
        d["forn"][forn] += 1
        d["forn_val"][forn] += ct[4] or 0
        if ct[4] and ct[4] > 0:
            d["contratos"].append(ct[4])
    linhas = []
    for nome, d in por.items():
        n = len(d["eds"])
        nf = len(d["forn"])
        tot_ct = sum(d["forn"].values())
        top3 = sum(v for _, v in d["forn"].most_common(3))
        ex = sorted(d["eds"], key=lambda e: -(e[10] or 0))
        amostra, vistos = [], set()
        for e in ex[len(ex) // 3:] + ex[:len(ex) // 3]:   # evita só os maiores valores
            if e[3] in vistos:
                continue
            vistos.add(e[3])
            amostra.append({"orgao": e[4], "uf": e[6], "municipio": e[7], "valor": e[10],
                            "objeto": re.sub(r"\s+", " ", (e[1] or ""))[:220], "id": e[0]})
            if len(amostra) >= exemplos:
                break
        linhas.append({
            "solucao": nome, "familia": d["fam"], "produto": d["fam"] not in NAO_PRODUTO and nome != "Não classificado",
            "editais": n, "orgaos": len(d["orgaos"]), "municipios": len(d["mun"]), "ufs": len(d["ufs"]),
            "municipal": round(100 * d["esferas"]["M"] / n), "valor_mediano": _med(d["valores"]),
            "valor_total": round(sum(d["valores"])), "pct_locacao": round(100 * d["locacao"] / n),
            "pct_disputa": round(100 * d["disputa"] / n), "contratos": tot_ct, "fornecedores": nf,
            "contrato_mediano": _med(d["contratos"]),
            "top3_pct": round(100 * top3 / tot_ct) if tot_ct else None,
            "top_fornecedores": [{"nome": f, "contratos": c, "valor": round(d["forn_val"][f])}
                                 for f, c in d["forn"].most_common(5)],
            "por_mes": dict(sorted(d["meses"].items())), "exemplos": amostra,
        })
    linhas.sort(key=lambda x: -x["orgaos"])
    dias = [r[0] for r in con.execute("select distinct dia from coleta where endpoint='publicacao' order by dia")]
    # Detalhe do período por mês, para o painel dizer quais meses estão completos e quais só em parte.
    por_mes_dias = collections.defaultdict(list)
    for d_ in dias:
        por_mes_dias[d_[:6]].append(d_)
    meses_det = []
    for m, ds in sorted(por_mes_dias.items()):
        ano, mes = int(m[:4]), int(m[4:])
        no_mes = calendar.monthrange(ano, mes)[1]
        meses_det.append({"mes": f"{m[:4]}-{m[4:]}", "dias": len(ds), "dias_no_mes": no_mes,
                          "de": ds[0], "ate": ds[-1], "completo": len(ds) == no_mes})
    res = {"gerado_em": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
           "periodo": {"dias_coletados": len(dias), "de": dias[0] if dias else None, "ate": dias[-1] if dias else None,
                       "meses": [m for m in meses if m], "meses_detalhe": meses_det},
           "total_software": len(sol), "solucoes": linhas}
    with open(os.path.join(saida, "software_produto.json"), "w") as f:
        json.dump(res, f, ensure_ascii=False)
    modelo = open(os.path.join(AQUI, "software_produto_modelo.html"), encoding="utf-8").read()
    with open(os.path.join(saida, "software_produto.html"), "w", encoding="utf-8") as f:
        f.write(modelo.replace("/*DADOS*/null", json.dumps(res, ensure_ascii=False)))
    return res


if __name__ == "__main__":
    r = gerar()
    print(f"{r['total_software']} editais de software; {len(r['solucoes'])} soluções")
