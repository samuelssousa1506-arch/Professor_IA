import os
import base64
import secrets
import re
import sqlite3

import random
import time
import requests
import markdown as md
import bleach
from contextlib import closing
from functools import wraps
from dotenv import load_dotenv
from io import BytesIO
from datetime import datetime, timedelta
from flask import Flask, Request, make_response, render_template, request, redirect, url_for, session, send_file, flash, abort
from werkzeug.exceptions import RequestEntityTooLarge
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import generate_password_hash, check_password_hash
from jinja2.sandbox import SandboxedEnvironment
from jinja2 import StrictUndefined, TemplateSyntaxError, UndefinedError
from docx import Document
from docx.shared import Pt, Mm, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
from docx.oxml.ns import qn
from docx.oxml import OxmlElement
from htmldocx import HtmlToDocx
from xhtml2pdf import pisa
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from bs4 import BeautifulSoup

from persistence import DatabaseError, IntegrityError, adicionar_coluna, conectar
from documentos_layout import MODULOS_QUESTOES, dados_cabecalho, estilizar_questoes, ler_logo_escola, nome_instituicao
from correcao import MAX_ENVIO, MAX_PAGINAS, corrigir


class RequisicaoProfessor(Request):
    @property
    def max_content_length(self):
        return MAX_ENVIO if self.endpoint == 'corrigir_avaliacao' else super().max_content_length

    def _get_file_stream(self, total_content_length, content_type, filename=None, content_length=None):
        if self.endpoint == 'corrigir_avaliacao':
            return BytesIO()
        return super()._get_file_stream(total_content_length, content_type, filename, content_length)

load_dotenv()
app = Flask(__name__)
app.request_class = RequisicaoProfessor
app.secret_key = os.environ.get('FLASK_SECRET_KEY', '').strip()
if not app.secret_key:
    raise RuntimeError('Configure FLASK_SECRET_KEY antes de iniciar o Professor IA.')

DATABASE_PATH = os.environ.get('DATABASE_PATH', 'database.db')
app.config['SESSION_COOKIE_NAME'] = 'professor_ia_session'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('SESSION_COOKIE_SECURE', '1') != '0'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

@app.context_processor
def injetar_token_csrf():
    def csrf_token():
        if '_csrf_token' not in session:
            session['_csrf_token'] = secrets.token_urlsafe(32)
        return session['_csrf_token']
    return {'csrf_token': csrf_token}


@app.before_request
def verificar_csrf():
    if request.method == 'POST':
        if request.endpoint == 'corrigir_avaliacao' and not session.get('logged_in'):
            return redirect(url_for('login'))
        esperado = session.get('_csrf_token')
        recebido = request.form.get('_csrf_token', '')
        if not esperado or not secrets.compare_digest(esperado.encode(), recebido.encode()):
            abort(400, 'Formulário expirado. Recarregue a página e tente novamente.')


@app.before_request
def atualizar_conta_da_sessao():
    if not session.get('logged_in'):
        return
    with closing(conectar(DATABASE_PATH)) as conn:
        conta = conn.execute(
            "SELECT nome, escola, role, ativo FROM usuarios WHERE LOWER(email) = ?",
            (session.get('user_email'),),
        ).fetchone()
    if not conta or not conta[3]:
        session.clear()
        return
    for chave, valor in zip(('user_name', 'user_school', 'user_role'), conta[:3]):
        if session.get(chave) != valor:
            session[chave] = valor


# 1. MAPEAMENTO DAS CHAVES DE IA
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# Chave opcional do Mistral — usada apenas como reforço extra (gratuito) caso
# os modelos do Gemini falhem em sequência. Se não configurada, é ignorada.
MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "").strip()

# Dicionário de módulos unificado
MODULOS = {
    'plano': {'nome': 'Plano de Aula', 'icone': 'fa-book'},
    'bimestral': {'nome': 'Planejamento Bimestral', 'icone': 'fa-calendar-check'},
    'atividades': {'nome': 'Banco de Atividades', 'icone': 'fa-list-check'},
    'avaliacoes': {'nome': 'Gerador de Provas', 'icone': 'fa-file-signature'},
    'simulados': {'nome': 'Simulados', 'icone': 'fa-clipboard-question'},
    'sequencia': {'nome': 'Sequência Didática', 'icone': 'fa-layer-group'},
    'duvidas': {'nome': 'Tira-Dúvidas com IA', 'icone': 'fa-circle-question'},
    'relatorios': {'nome': 'Relatórios Pedagógicos', 'icone': 'fa-chart-line'},
    'inclusao': {'nome': 'Plano de Inclusão / AEE', 'icone': 'fa-hands-asl-interpreting'},
    'projetos': {'nome': 'Projetos Interdisciplinares', 'icone': 'fa-diagram-project'},
    'alfabetizacao': {'nome': 'Alfabetização e Reforço de Leitura', 'icone': 'fa-spell-check'}
}

app.jinja_env.globals['modulos_menu'] = MODULOS
app.jinja_env.globals['modulos_com_correcao'] = MODULOS_QUESTOES
MAX_QUESTOES = 90
app.jinja_env.globals['max_questoes'] = MAX_QUESTOES

TIPOS_SIMULADO = [
    "Simulado Bimestral / Revisão de Conteúdo",
    "Simulado tipo ENEM",
    "Simulado tipo Vestibular",
    "Simulado SAEB / Prova Brasil",
    "Simulado de Concurso Público",
    "Simulado Geral / Diagnóstico"
]

NIVEIS_LEITURA = [
    "Pré-silábico (não reconhece letras/sons)",
    "Silábico sem valor sonoro (junta símbolos sem som correspondente)",
    "Silábico com valor sonoro (associa algumas letras ao som)",
    "Silábico-alfabético (mistura sílabas e letras corretamente)",
    "Alfabético com dificuldades (lê, mas troca/omite letras, lê devagar)",
    "Alfabético fluente com dificuldade de interpretação (lê bem, mas não compreende)"
]

FOCOS_ALFABETIZACAO = [
    "Consciência Fonológica (rimas, sons, sílabas)",
    "Reconhecimento de Letras (alfabeto, maiúsculas/minúsculas)",
    "Formação de Sílabas",
    "Leitura de Palavras",
    "Leitura de Frases e Textos Curtos",
    "Fluência Leitora (velocidade e ritmo)",
    "Compreensão Leitora (interpretação)",
    "Escrita Espontânea",
    "Ortografia Básica",
    "Gosto pela Leitura / Motivação"
]

TIPOS_ATIVIDADE = [
    "Interpretação de texto", "Questões objetivas", "Questões subjetivas", "Produção textual",
    "Atividade de leitura (alfabetização)", "Complete as lacunas", "Ligue as colunas",
    "Verdadeiro ou falso", "Caça-palavras", "Cruzadinha", "Sequência lógica",
    "Ordenação de frases", "Escrita de palavras", "Formação de frases", "Problemas matemáticos",
    "Atividade ilustrada", "Recorte e cole", "Pintura educativa", "Pesquisa", "Debate em sala",
    "Trabalho em grupo", "Atividade prática", "Revisão de conteúdo", "Exercícios para reforço"
]

TIPOS_PROJETO = [
    "Feira de Ciências", "Feira Cultural", "Feira Literária", "Mostra Pedagógica", "Visita Técnica",
    "Aula de Campo", "Projeto Interdisciplinar", "Projeto de Leitura", "Projeto de Escrita",
    "Projeto Ambiental", "Projeto de Sustentabilidade", "Projeto de História Local",
    "Projeto de Cultura Popular", "Projeto de Consciência Negra", "Projeto de Educação Financeira",
    "Projeto de Saúde", "Projeto Esportivo", "Gincana Educativa", "Culminância",
    "Exposição de Trabalhos", "Oficina", "Seminário", "Palestra", "Teatro", "Musical",
    "Produção de Podcast", "Produção de Vídeo", "Robótica Educacional", "Clube de Ciências",
    "Clube de Leitura", "Horta Escolar", "Outro"
]

# =====================================================================
# TEXTO OFICIAL FIXO — COMPETÊNCIAS GERAIS DA EDUCAÇÃO BÁSICA (BNCC, 2018)
# Fixado no backend (não gerado pela IA) para garantir fidelidade 100% ao
# texto oficial do MEC em todo Planejamento Bimestral, independente do tema.
# =====================================================================
COMPETENCIAS_GERAIS_BNCC = [
    "Valorizar e utilizar os conhecimentos historicamente construídos sobre o mundo físico, social, cultural e digital para entender e explicar a realidade, continuar aprendendo e colaborar para a construção de uma sociedade justa, democrática e inclusiva.",
    "Exercitar a curiosidade intelectual e recorrer à abordagem própria das ciências, incluindo a investigação, a reflexão, a análise crítica, a imaginação e a criatividade, para investigar causas, elaborar e testar hipóteses, formular e resolver problemas e criar soluções (inclusive tecnológicas) com base nos conhecimentos das diferentes áreas.",
    "Valorizar e fruir as diversas manifestações artísticas e culturais, das locais às mundiais, e também participar de práticas diversificadas da produção artístico-cultural.",
    "Utilizar diferentes linguagens – verbal (oral ou visual-motora, como Libras, e escrita), corporal, visual, sonora e digital –, bem como conhecimentos das linguagens artística, matemática e científica, para se expressar e partilhar informações, experiências, ideias e sentimentos em diferentes contextos e produzir sentidos que levem ao entendimento mútuo.",
    "Compreender, utilizar e criar tecnologias digitais de informação e comunicação de forma crítica, significativa, reflexiva e ética nas diversas práticas sociais (incluindo as escolares) para se comunicar, acessar e disseminar informações, produzir conhecimentos, resolver problemas e exercer protagonismo e autoria na vida pessoal e coletiva.",
    "Valorizar a diversidade de saberes e vivências culturais e apropriar-se de conhecimentos e experiências que lhe possibilitem entender as relações próprias do mundo do trabalho e fazer escolhas alinhadas ao exercício da cidadania e ao seu projeto de vida, com liberdade, autonomia, consciência crítica e responsabilidade.",
    "Argumentar com base em fatos, dados e informações confiáveis, para formular, negociar e defender ideias, pontos de vista e decisões comuns que respeitem e promovam os direitos humanos, a consciência socioambiental e o consumo responsável em âmbito local, regional e global, com posicionamento ético em relação ao cuidado de si mesmo, dos outros e do planeta.",
    "Conhecer-se, apreciar-se e cuidar de sua saúde física e emocional, compreendendo-se na diversidade humana e reconhecendo suas emoções e as dos outros, com autocrítica e capacidade para lidar com elas.",
    "Exercitar a empatia, o diálogo, a resolução de conflitos e a cooperação, fazendo-se respeitar e promovendo o respeito ao outro e aos direitos humanos, com acolhimento e valorização da diversidade de indivíduos e de grupos sociais, seus saberes, identidades, culturas e potencialidades, sem preconceitos de qualquer natureza.",
    "Agir pessoal e coletivamente com autonomia, responsabilidade, flexibilidade, resiliência e determinação, tomando decisões com base em princípios éticos, democráticos, inclusivos, sustentáveis e solidários.",
]

def montar_prova_duas_colunas(html_questoes):
    """
    Recebe o HTML das questões (cada uma em <div class="questao-item">) e
    monta um bloco de texto em 2 colunas reais (CSS column-count), fonte
    Arial 12 — sem o gabarito.

    Retorna uma TUPLA (bloco_colunas_html, gabarito_html). O gabarito NUNCA
    é incluído no bloco impresso/exportado — ele é devolvido separadamente
    para ser exibido apenas na aba "Informações Pedagógicas" (tela do
    professor), nunca na prova/simulado do aluno.

    IMPORTANTE: usamos column-count (fluxo de texto tipo "jornal") em vez de
    uma tabela HTML de 2 colunas fixas. Uma tabela força uma divisão rígida
    de questões entre as colunas; quando uma questão é maior que as outras,
    o navegador precisa manter a "linha" da tabela inteira, criando vãos
    enormes na impressão. Com column-count, o texto flui naturalmente e
    quebra de página corretamente.
    """
    soup = BeautifulSoup(html_questoes, 'html.parser')
    itens = soup.find_all('div', class_='questao-item')
    gabarito_tag = soup.find('div', class_='gabarito-prova')
    gabarito_html = str(gabarito_tag) if gabarito_tag else ''

    if not itens:
        # Rede de segurança: a IA não usou as divs esperadas — devolve sem split, mas já com a fonte correta.
        conteudo_sem_gabarito = html_questoes
        if gabarito_tag:
            conteudo_sem_gabarito = conteudo_sem_gabarito.replace(str(gabarito_tag), '')
        return conteudo_sem_gabarito, gabarito_html

    instrucoes = soup.find(class_="instrucoes-simulado")
    questoes_html = "".join(str(i) for i in itens)

    bloco_colunas = f"""
    <div class="prova-colunas">
        {questoes_html}
    </div>
    """
    orientacoes = str(instrucoes) if instrucoes else (
        '<div class="instrucoes-simulado"><p><strong>Orientações</strong></p>'
        '<p>Leia cada questão com atenção. Nas questões objetivas, marque a alternativa solicitada.</p></div>'
    )
    return orientacoes + bloco_colunas, gabarito_html


def montar_html_competencias_gerais():
    ordinais = ["1ª", "2ª", "3ª", "4ª", "5ª", "6ª", "7ª", "8ª", "9ª", "10ª"]
    itens = "".join(
        f"<p><strong>{ordinais[i]}</strong> - {texto}</p>"
        for i, texto in enumerate(COMPETENCIAS_GERAIS_BNCC)
    )
    return f'<h5 class="doc-secao-titulo">Competências Gerais da Educação Básica</h5><div class="doc-secao-corpo">{itens}</div>'

def sanitizar_saida_html(texto):
    """
    Rede de segurança: mesmo instruindo o Gemini a responder em HTML puro,
    modelos de linguagem eventualmente retornam sintaxe Markdown (###, **, *).
    Esta função detecta esse padrão e converte para HTML real antes de renderizar.
    """
    texto = texto.strip()

    # Heurística: se encontrarmos marcadores clássicos de Markdown, convertemos.
    parece_markdown = bool(re.search(r'(^|\n)#{2,6}\s|\*\*[^*]+\*\*|(^|\n)\*\s|(^|\n)-\s', texto))

    if parece_markdown:
        texto = md.markdown(texto, extensions=['tables', 'nl2br', 'sane_lists'])

    return texto.strip()

# =====================================================================
# SANITIZAÇÃO DE SEGURANÇA (PROTEÇÃO CONTRA XSS)
# =====================================================================
# Diferente de sanitizar_saida_html() acima (que só converte Markdown -> HTML),
# esta função REMOVE de fato tags/atributos perigosos (<script>, onerror=,
# javascript:, <iframe>, etc.) usando uma allowlist. É aplicada tanto ao HTML
# gerado pela IA quanto ao HTML digitado manualmente pelo professor na edição
# de material, antes de qualquer gravação no banco de dados.
TAGS_HTML_PERMITIDAS = [
    'h4', 'h5', 'h6', 'p', 'strong', 'em', 'b', 'i', 'u', 'br', 'hr',
    'ul', 'ol', 'li', 'div', 'span',
    'table', 'thead', 'tbody', 'tr', 'th', 'td',
    'a',
]
ATRIBUTOS_HTML_PERMITIDOS = {
    '*': ['class'],
    'a': ['href', 'title', 'target', 'rel'],
    'div': ['data-linhas'],
}
PROTOCOLOS_URL_PERMITIDOS = ['http', 'https', 'mailto']

def sanitizar_html_seguro(html):
    """Remove scripts, handlers de evento e outras tags/atributos perigosos,
    preservando apenas a formatação usada pelo sistema. Uso obrigatório em
    qualquer HTML que venha de fora (IA ou digitado pelo usuário) antes de
    ser salvo no banco ou renderizado com | safe."""
    if not html:
        return html
    limpo = bleach.clean(
        html,
        tags=TAGS_HTML_PERMITIDAS,
        attributes=ATRIBUTOS_HTML_PERMITIDOS,
        protocols=PROTOCOLOS_URL_PERMITIDOS,
        strip=True,
    )
    return limpo

def obter_fallback_pedagogico(falhas):
    codigos = {codigo for _, codigo in falhas}
    if not falhas:
        return 'A geração por IA ainda não foi configurada. Entre em contato com a administração.'
    if 429 in codigos:
        return 'A IA atingiu o limite de uso. Aguarde a renovação da cota ou fale com a administração.'
    if codigos & {503, 502, 504, 'timeout'}:
        return 'O serviço de IA está temporariamente indisponível. Seus dados continuam no formulário para tentar novamente.'
    if codigos & {401, 402, 403, 'chave'}:
        return 'O acesso aos serviços de IA está bloqueado. A administração precisa verificar as chaves e a cota dos provedores.'
    return 'Não foi possível gerar o material. Tente novamente em instantes.'


def limpar_chave_gemini(chave_bruta):
    """Isola a chave de API do Gemini de qualquer formatação acidental
    (colchetes, aspas, URL completa colada por engano etc.)."""
    match = re.search(r'(AIzaSy[A-Za-z0-9_-]+|AQ\.[A-Za-z0-9_-]+)', chave_bruta or '')
    if match:
        return match.group(1).strip()
    chave_limpa = (chave_bruta or '').replace("[", "").replace("]", "").replace("'", "").replace('"', '')
    if "key=" in chave_limpa:
        chave_limpa = chave_limpa.split("key=")[-1]
    if ")" in chave_limpa:
        chave_limpa = chave_limpa.split(")")[-1]
    return chave_limpa.strip()

def executar_geracao_ia(**kwargs):
    tipo_modulo = kwargs.get('tipo_modulo', 'Banco de Atividades')
    tema = kwargs.get('tema', '')
    disciplina = kwargs.get('disciplina', 'Geral')
    ano = kwargs.get('ano', 'Geral')
    bncc = kwargs.get('bncc', '')
    tipo_prova = kwargs.get('tipo_prova', 'Mista')
    qtd_questoes = kwargs.get('qtd_questoes', '10')
    quantidade_esperada = {
        'Gerador de Provas': qtd_questoes,
        'Banco de Atividades': qtd_questoes,
        'Simulados': kwargs.get('qtd_questoes_simulado', '20'),
    }.get(tipo_modulo)
    nivel = kwargs.get('nivel', 'Médio')
    nome_professor = kwargs.get('nome_professor', 'Professor(a)')
    nome_escola = nome_instituicao(kwargs.get('nome_escola'))
    usuario_email = kwargs.get('usuario_email', '')

    # Campos específicos do Planejamento Bimestral (formato oficial SEMED)
    numero_plano = kwargs.get('numero_plano', '')
    bimestre = kwargs.get('bimestre', '1º BIM')
    data_inicio = kwargs.get('data_inicio', '')
    data_fim = kwargs.get('data_fim', '')
    turma = kwargs.get('turma', '')
    turno = kwargs.get('turno', '')
    modalidade = kwargs.get('modalidade', 'Presencial')
    ano_letivo = kwargs.get('ano_letivo', '')
    inep = kwargs.get('inep', '')
    endereco_escola = kwargs.get('endereco_escola', '')
    cidade_escola = kwargs.get('cidade_escola', '')
    estado_escola = kwargs.get('estado_escola', 'MA')
    zona_escola = kwargs.get('zona_escola', '')
    telefone_escola = kwargs.get('telefone_escola', '')
    email_escola = kwargs.get('email_escola', '')
    observacoes = kwargs.get('observacoes', '')

    # -----------------------------------------------------------------
    # EXTRAÇÃO CIRÚRGICA DA CHAVE COM REGEX (Ignora qualquer formatação de link)
    # -----------------------------------------------------------------
    chave_limpa = limpar_chave_gemini(GEMINI_API_KEY)
    # -----------------------------------------------------------------

    # 2. CONSTRUÇÃO DO PROMPT PEDAGÓGICO
    regras_formato = """
        REGRAS OBRIGATÓRIAS DE FORMATAÇÃO DA SAÍDA:
        - Responda ESTRITAMENTE em HTML puro e semântico (tags: h4, h5, p, strong, em, ul, ol, li, table, thead, tbody, tr, th, td, div).
        - NUNCA utilize sintaxe Markdown (proibido: #, ##, ###, **texto**, *item*, -, ```). Se precisar de negrito use <strong>, se precisar de título use <h4>/<h5>, se precisar de lista use <ul><li>.
        - NUNCA inclua delimitadores de bloco de código como ```html ou ```.
        - Use <table class="tabela-bncc"> quando fizer sentido organizar habilidades BNCC, cronogramas ou critérios de avaliação em formato tabular.
    """
    if tipo_modulo == 'Tira-Dúvidas com IA':
        template_ativo = obter_prompt_ativo('duvidas')
        prompt = renderizar_prompt(template_ativo, {'tema': tema, 'regras_formato': regras_formato})
    elif tipo_modulo == 'Planejamento Bimestral':
        numero_final = numero_plano.strip() or str(random.randint(10000, 99999))
        ano_letivo_final = ano_letivo.strip() or str(datetime.now().year)
        criado_em = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
        turma_completa = f"{ano} | ({turma}) | {turno}".upper() if turma or turno else ano.upper()
        periodo_execucao = f"{data_inicio} a {data_fim}" if data_inicio and data_fim else "[preencher período de execução]"

        prompt = f"""
        Atue como um Especialista em Planejamento Pedagógico Escolar, com domínio profundo da BNCC (Base Nacional Comum Curricular), da LDB (Lei nº 9.394/96) e do DCTMA (Documento Curricular do Território Maranhense).
        Gere um PLANEJAMENTO BIMESTRAL completo e oficial, seguindo EXATAMENTE a estrutura, ordem de seções e nível de detalhamento abaixo — este é o modelo oficial usado pela Secretaria Municipal de Educação, e deve ser reproduzido fielmente.

        {regras_formato}
        REGRA ADICIONAL CRÍTICA: Não gere você mesmo a seção "Competências Gerais da Educação Básica". No lugar exato indicado abaixo, insira apenas o marcador literal <!--COMPETENCIAS_GERAIS_AQUI--> (sem nenhum texto ao redor, sem tags H5, apenas o comentário HTML). Esse marcador será substituído automaticamente pelo sistema pelo texto oficial completo.

        ESTRUTURA OBRIGATÓRIA DO DOCUMENTO, NESTA ORDEM EXATA:

        1. <div class="doc-cabecalho-oficial">
           Inclua, em formato de linhas rotuladas (<p><strong>RÓTULO:</strong> valor</p>):
           INEP: {inep or '[preencher]'}
           ESCOLA: {nome_escola}
           ENDEREÇO: {endereco_escola or '[preencher endereço]'}
           CIDADE: {cidade_escola or '[preencher cidade]'} ESTADO: {estado_escola}
           ZONA: {zona_escola or '[preencher]'} TELEFONE: {telefone_escola or '[preencher]'} EMAIL: {email_escola or '[preencher]'}
           </div>

        2. <h2 class="doc-titulo-oficial">PLANO BIMESTRAL #{numero_final}</h2>

        3. <div class="doc-metadata-oficial">
           Em linhas rotuladas, exatamente nesta ordem:
           BIMESTRAL // {modalidade}
           {bimestre} {periodo_execucao}
           TURMA: {turma_completa}
           COMP. CURR.: {disciplina}
           EXECUÇÃO: {periodo_execucao}
           CRIADO EM: {criado_em}
           PROFESSOR(A): {nome_professor}
           ANO LETIVO: {ano_letivo_final}
           </div>

        4. <!--COMPETENCIAS_GERAIS_AQUI-->

        5. <h5 class="doc-secao-titulo">Competências Específicas de {disciplina}</h5>
           Liste, numeradas (1ª, 2ª, 3ª...), as competências específicas oficiais da BNCC para a área de conhecimento à qual "{disciplina}" pertence (ex: Ciências da Natureza, Matemática, Linguagens, Ciências Humanas), voltadas ao Ensino Fundamental — Anos Finais. Seja fiel ao texto oficial, sem inventar.

        6. <h5 class="doc-secao-titulo">Unidades Temáticas</h5>
           Identifique a(s) unidade(s) temática(s) da BNCC relacionada(s) ao tema "{tema}" para a série/ano "{ano}", no formato "Nome da Unidade / {ano}".

        7. <h5 class="doc-secao-titulo">Objetos de Conhecimento</h5>
           Liste os objetos de conhecimento relacionados ao tema, cada um seguido de "UNIDADE: [nome da unidade] / {ano}".

        8. <h5 class="doc-secao-titulo">Habilidades</h5>
           Liste as habilidades da BNCC pertinentes (formato: código - descrição completa da habilidade). Priorize o código informado pelo professor ({bncc if bncc else 'nenhum código específico informado — selecione os mais adequados ao tema'}) e complemente com habilidades relacionadas do mesmo objeto de conhecimento.

        9. <h5 class="doc-secao-titulo">Sugestões Metodológicas</h5>
           Lista <ul><li> com 8 a 10 sugestões práticas e variadas de condução das aulas ao longo do bimestre (leitura, TIC, debates, mapas conceituais, saída de campo, mostra científica, etc.), adaptadas ao tema e à realidade do Maranhão quando pertinente.

        10. <h5 class="doc-secao-titulo">Avaliação</h5>
            Lista <ul><li> com os instrumentos avaliativos do bimestre (ex: Avaliação Bimestral, Seminários, Trabalhos individuais e em grupo, etc.), adequados ao tema.

        11. <h5 class="doc-secao-titulo">Recursos</h5>
            Lista <ul><li> com os recursos didáticos necessários (materiais, equipamentos, tecnologia).

        12. <h5 class="doc-secao-titulo">Referências</h5>
            Liste em linhas simples (sem bullets), formato ABNT simplificado:
            BRASIL. Ministério da Educação. Documento Curricular do Território Maranhense (DCTMA): para o ensino fundamental. Rio de Janeiro: FGV, [ano mais recente conhecido].
            BRASIL. Ministério da Educação. Base Nacional Comum Curricular (BNCC). Brasília, 2018.
            E, se pertinente ao tema/disciplina, uma referência bibliográfica de livro didático real e amplamente reconhecido (não invente autores/obras).

        13. <h5 class="doc-secao-titulo">Observações Pertinentes</h5>
            {f'Inclua o seguinte texto informado pelo professor: "{observacoes}"' if observacoes else 'Deixe um parágrafo curto padrão indicando que não há observações adicionais registradas, ou omita se preferir deixar em branco.'}

        DADOS DE CONFIGURAÇÃO DO ESCOPO:
        - Componente/Disciplina: {disciplina}
        - Ano/Série Escolar: {ano}
        - Tema Central / Objeto de Estudo: {tema}
        - Código de Habilidade BNCC Alvo: {bncc}
        """
    elif tipo_modulo == 'Sequência Didática':
        quantidade_aulas = kwargs.get('quantidade_aulas', '5').strip() or '5'
        duracao_aula = kwargs.get('duracao', '').strip()
        objetivo_geral_informado = kwargs.get('objetivo', '').strip()
        objetivos_especificos = kwargs.get('objetivos_especificos', '').strip()
        perfil_turma = kwargs.get('perfil_turma', '').strip()
        dificuldades_turma = kwargs.get('dificuldades_turma', '').strip()
        recursos_disponiveis = kwargs.get('recursos_disponiveis', '').strip()
        metodologia_preferida = kwargs.get('metodologia_preferida', '').strip()

        try:
            qtd_aulas_num = max(1, min(int(quantidade_aulas), 20))
        except ValueError:
            qtd_aulas_num = 5

        template_ativo = obter_prompt_ativo('sequencia')
        prompt = renderizar_prompt(template_ativo, {
            'tema': tema, 'disciplina': disciplina, 'ano': ano, 'regras_formato': regras_formato,
            'qtd_aulas': qtd_aulas_num, 'duracao_aula': duracao_aula, 'bncc': bncc,
            'nome_professor': nome_professor, 'nome_escola': nome_escola,
            'objetivo_geral_informado': objetivo_geral_informado, 'objetivos_especificos': objetivos_especificos,
            'perfil_turma': perfil_turma, 'dificuldades_turma': dificuldades_turma,
            'recursos_disponiveis': recursos_disponiveis, 'metodologia_preferida': metodologia_preferida,
        })
    elif tipo_modulo == 'Gerador de Provas':
        template_ativo = obter_prompt_ativo('avaliacoes')
        prompt = renderizar_prompt(template_ativo, {
            'tema': tema, 'disciplina': disciplina, 'ano': ano, 'regras_formato': regras_formato,
            'qtd_questoes': qtd_questoes, 'tipo_prova': tipo_prova, 'bncc': bncc, 'nivel': nivel,
        })
    elif tipo_modulo == 'Simulados':
        tipo_simulado = kwargs.get('tipo_simulado', 'Simulado Geral / Diagnóstico')
        duracao_simulado = kwargs.get('duracao_simulado', '').strip()
        qtd_questoes_simulado = kwargs.get('qtd_questoes_simulado', '20').strip() or '20'
        duracao_sugerida = duracao_simulado
        if not duracao_sugerida:
            try:
                duracao_sugerida = f"aproximadamente {int(qtd_questoes_simulado) * 3} minutos"
            except ValueError:
                duracao_sugerida = "a critério do professor"

        prompt = f"""
        Atue como um Especialista em Avaliação Pedagógica e Elaboração de Simulados, com domínio profundo da BNCC, da LDB (Lei nº 9.394/96) e do DCTMA (Documento Curricular do Território Maranhense).
        Gere um SIMULADO completo sobre o(s) tema(s)/conteúdo(s) "{tema}", disciplina "{disciplina}", ano/série "{ano}".
        Tipo de simulado: {tipo_simulado}.
        NÃO gere nenhum cabeçalho com nome de escola, professor, aluno ou data — isso já é adicionado automaticamente pelo sistema.

        {regras_formato}

        SUA RESPOSTA DEVE TER DUAS PARTES, NESTA ORDEM, SEPARADAS PELO MARCADOR LITERAL EXATO <!--INFO_PEDAGOGICA--> (sem nenhum texto ao redor do marcador):

        ============ PARTE 1 — O SIMULADO EM SI (vai para o documento impresso/exportado) ============
        1. Inicie com <div class="instrucoes-simulado"><p><strong>Duração sugerida:</strong> {duracao_sugerida}</p><p><strong>Instruções:</strong> [orientações curtas e claras ao aluno sobre como responder, adequadas ao tipo de simulado "{tipo_simulado}"]</p></div>
        2. Gere exatamente {qtd_questoes_simulado} questões, cobrindo de forma equilibrada o(s) conteúdo(s)/tema(s) informado(s). Se mais de um conteúdo/tema foi informado, distribua as questões proporcionalmente entre eles.
        3. Varie o nível de dificuldade ao longo do simulado (fácil, médio, difícil) de forma progressiva ou intercalada, mesmo que o nível informado seja único — isso é característico de simulados reais. Se o nível informado for "Misto", isso é ainda mais importante.
        4. Cada questão DEVE estar envolvida em <div class="questao-item">...</div> (uma div por questão, obrigatório para a diagramação em colunas).
        5. Utilize estritamente numeração sequencial de dois dígitos seguida de ponto (Exemplo: 01., 02., 03.).
        6. Sempre inclua a diretriz BNCC entre parênteses logo após o número. Exemplo: '01. (EF09MA02) '.
        7. Todo o texto do enunciado da pergunta DEVE estar encapsulado dentro da tag HTML <strong>...</strong>.
        8. Para questões objetivas, organize alternativas perfeitamente alinhadas verticalmente de a) até d) separadas por quebras de linha <br>.
        9. Para questões discursivas, use data-linhas no bloco da questão, conforme a extensão da resposta esperada.
        10. Após a última questão, inclua <div class="gabarito-prova"><h5>Gabarito</h5>[resposta correta de cada questão, apenas número + alternativa, de forma resumida]</div>.

        ============ PARTE 2 — INFORMAÇÕES PEDAGÓGICAS (fica visível só na tela do sistema, NUNCA é exportada/impressa) ============
        Após o marcador <!--INFO_PEDAGOGICA-->, gere, cada uma como <h5>[Título]</h5>:
        - Objetivos: o que se espera diagnosticar/revisar com este simulado.
        - Matriz de Referência: uma <table> com colunas "Questão", "Habilidade BNCC", "Nível de Dificuldade", uma linha por questão gerada — replicando o formato de matriz de referência usado em simulados oficiais (tipo SAEB/ENEM).
        - Fundamentação Legal: artigo pertinente da LDB (Lei 9.394/96) e eixo/orientação do DCTMA relacionados ao(s) tema(s).
        - Configuração Utilizada: resuma em lista — Disciplina: {disciplina}; Ano/Série: {ano}; Tipo de Simulado: {tipo_simulado}; Nível: {nivel}; Quantidade de questões: {qtd_questoes_simulado}; Duração sugerida: {duracao_sugerida}.
        - Metodologia de Aplicação: sugestões de como aplicar este simulado (condições de sala, correção, uso dos resultados para intervenção pedagógica).
        """
    else:
        prompt = f"""
        Atue como um Especialista em Design Pedagógico e Elaboração de Conteúdo Escolar Avançado, com domínio profundo da BNCC, da LDB (Lei nº 9.394/96) e do DCTMA (Documento Curricular do Território Maranhense).
        Gere o conteúdo completo e detalhado para o documento estruturado do módulo '{tipo_modulo}'.
        NÃO gere nenhum cabeçalho com nome de escola, professor, aluno ou data — o cabeçalho do documento já é adicionado automaticamente pelo sistema. Comece diretamente pelo conteúdo pedagógico.

        FUNDAMENTAÇÃO LEGAL OBRIGATÓRIA:
        Todo o conteúdo pedagógico deve estar alinhado e referenciar explicitamente, quando aplicável:
        1. BNCC — cite a(s) competência(s) geral(is) e a(s) habilidade(s) específica(s) trabalhada(s).
        2. LDB (Lei nº 9.394/96) — cite o artigo pertinente aos princípios/fins da educação relacionados ao tema.
        3. DCTMA — cite o eixo ou orientação curricular do território maranhense relacionado.
        Inclua uma seção final <h5>Fundamentação Legal</h5> resumindo essas referências.

        DADOS DE CONFIGURAÇÃO DO ESCOPO:
        - Componente/Disciplina: {disciplina}
        - Ano/Série Escolar: {ano}
        - Tema Central / Objeto de Estudo: {tema}
        - Código de Habilidade BNCC Alvo: {bncc}
        - Nível de Rigor Cognitivo: {nivel}
        {regras_formato}
        """
        if tipo_modulo == 'Banco de Atividades':
            tipos_selecionados = kwargs.get('tipos_atividade', []) or ['Questões objetivas']
            lista_tipos = ", ".join(tipos_selecionados)
            prompt += f"""
            DIRETRIZES DO BANCO DE ATIVIDADES:
            1. O professor selecionou os seguintes TIPOS DE ATIVIDADE, que devem OBRIGATORIAMENTE estar presentes no material, cada um em sua própria seção com <h5>[Nome do tipo de atividade]</h5>: {lista_tipos}.
            2. Adapte cada tipo de atividade ao ano/série "{ano}" e ao tema "{tema}" — para anos iniciais/alfabetização, use atividades mais visuais e lúdicas; para anos finais/médio, mais analíticas.
            3. Se o nível de dificuldade for "Misto", varie a dificuldade das questões dentro de cada seção (inclua fácil, médio e difícil).
            4. Para "Complete as lacunas", use "_______" para os espaços em branco.
            5. Para "Ligue as colunas", monte duas colunas usando uma <table>.
            6. Para "Verdadeiro ou Falso", numere as afirmações e inclua parênteses "( )" antes de cada uma para marcação.
            7. Para "Caça-palavras" e "Cruzadinha", gere a LISTA de palavras-chave relacionadas ao tema (não é necessário desenhar a grade visualmente, apenas a lista de palavras e uma breve instrução de como montá-la).
            8. Para atividades práticas/ilustradas/recorte e cole/pintura educativa, descreva claramente as instruções passo a passo para o professor aplicar em sala.
            9. Ao final de TODAS as seções com questões que tenham resposta certa (objetivas, lacunas, V/F, ligue as colunas, sequência lógica, problemas matemáticos), inclua uma seção final única <h5>Gabarito</h5> reunindo as respostas de todas essas atividades.
            """
        elif tipo_modulo == 'Projetos Interdisciplinares':
            duracao = kwargs.get('duracao', '')
            objetivo_geral_prof = kwargs.get('objetivo', '')
            tipos_projeto_sel = kwargs.get('tipos_projeto', []) or ['Projeto Interdisciplinar']
            lista_tipos_projeto = ", ".join(tipos_projeto_sel)
            prompt += f"""
            DIRETRIZES DO GERADOR DE PROJETOS PEDAGÓGICOS:
            O professor quer um projeto do(s) seguinte(s) tipo(s)/formato(s): {lista_tipos_projeto}. Combine as características desses formatos de forma coerente se mais de um for selecionado.
            Duração prevista informada pelo professor: {duracao or 'não informada — sugira uma duração adequada ao escopo do tema'}.
            Objetivo inicial informado pelo professor (use como norte, mas expanda): {objetivo_geral_prof or 'não informado — infira a partir do tema'}.

            ESTRUTURA OBRIGATÓRIA, NESTA ORDEM, cada uma como <h5>[Título da Seção]</h5>:
            1. Justificativa
            2. Objetivo Geral
            3. Objetivos Específicos (lista <ul><li>)
            4. Competências da BNCC (numeradas, relacionadas ao tema e à área)
            5. Habilidades da BNCC (código + descrição, relacionadas ao tema e ano/série "{ano}")
            6. Metodologia
            7. Cronograma (apresente como <table> com colunas Etapa / Descrição / Período, distribuído ao longo da duração informada)
            8. Recursos (lista <ul><li>)
            9. Desenvolvimento (descrição detalhada de como o projeto se desenrola do início ao fim)
            10. Avaliação
            11. Produto Final (o que será entregue/apresentado ao final)
            12. Referências (formato ABNT simplificado, incluindo BNCC e DCTMA; não invente autores)
            """
        elif tipo_modulo == 'Alfabetização e Reforço de Leitura':
            nivel_leitura = kwargs.get('nivel_leitura', '')
            dificuldades_observadas = kwargs.get('dificuldades_observadas', '')
            focos_selecionados = kwargs.get('focos_alfabetizacao', []) or ['Consciência Fonológica (rimas, sons, sílabas)']
            lista_focos = ", ".join(focos_selecionados)
            duracao_alfab = kwargs.get('duracao_alfabetizacao', '')
            eh_aluno_mais_velho = False
            try:
                eh_aluno_mais_velho = int(re.search(r'\d+', ano).group()) >= 4 if ano and re.search(r'\d+', ano) else False
            except Exception:
                eh_aluno_mais_velho = False

            prompt += f"""
            DIRETRIZES DO PLANO DE ALFABETIZAÇÃO E REFORÇO DE LEITURA:
            Este é um plano de INTERVENÇÃO INDIVIDUALIZADA para um aluno com defasagem de leitura/escrita, não uma atividade de sala genérica.

            DADOS DO ALUNO:
            - Refira-se à pessoa como "o(a) estudante", sem inventar identificação.
            - Ano/Série atual: {ano}
            - Nível de leitura/escrita diagnosticado pelo professor: {nivel_leitura or 'não informado — infira um nível plausível a partir das dificuldades descritas'}
            - Dificuldades observadas pelo professor: {dificuldades_observadas or 'não detalhadas — baseie-se no nível informado'}
            - Foco(s) de intervenção priorizado(s): {lista_focos}
            - Duração prevista do plano: {duracao_alfab or 'sugira uma duração adequada (geralmente 4 a 8 semanas)'}
            - Contexto/interesses do aluno informados pelo professor (use para escolher temas de textos e exemplos motivadores): {tema or 'não informado — escolha temas neutros e universalmente interessantes para a idade'}

            {"ATENÇÃO CRÍTICA: o aluno está no " + ano + ", ou seja, é mais velho que a idade típica de alfabetização inicial. NÃO use temas, personagens ou materiais infantilizados (nada de 'bichinhos fofos' ou temas de educação infantil). Use textos, palavras e contextos adequados à idade real do aluno (esportes, música, tecnologia, cotidiano adolescente, temas de interesse da faixa etária), mesmo trabalhando habilidades básicas de leitura. Isso é essencial para não constranger o aluno diante dos colegas." if eh_aluno_mais_velho else "Adeque a linguagem e os temas à faixa etária da educação infantil/anos iniciais, com abordagem lúdica."}

            ESTRUTURA OBRIGATÓRIA, cada uma como <h5>[Título]</h5>:
            1. Diagnóstico e Leitura da Situação — interprete o nível/dificuldades informados e explique o que isso significa na prática.
            2. Objetivos da Intervenção (geral e específicos).
            3. Habilidades da BNCC Relacionadas — competências/habilidades de Língua Portuguesa (alfabetização/leitura) pertinentes ao nível diagnosticado, com código quando aplicável.
            4. Estratégias e Metodologia — métodos de alfabetização reconhecidos (consciência fonológica, método fônico, silabação, leitura compartilhada, etc.), adaptados ao nível e à idade real do aluno.
            5. Sequência de Atividades Práticas — organize em blocos (ex: Semana 1, Semana 2...) com atividades concretas e progressivas, do mais simples ao mais complexo.
            6. Recursos Necessários.
            7. Envolvimento da Família — orientações simples para os responsáveis reforçarem em casa.
            8. Avaliação de Progresso — como o professor vai medir a evolução (indicadores observáveis, não apenas provas).
            9. Referências (formato ABNT simplificado; inclua BNCC, e se pertinente, autores reconhecidos de alfabetização como Magda Soares ou Emilia Ferreiro — não invente nomes/obras).
            """
        elif tipo_modulo == 'Plano de Aula':
            prompt += """
            SEÇÃO OBRIGATÓRIA — METODOLOGIAS E SUGESTÕES DE AULAS DIFERENCIADAS:
            Inclua, antes da conclusão do plano, uma seção <h5>Sugestões de Aulas Diferenciadas</h5> com pelo menos 3 a 4 propostas concretas e variadas para trabalhar o tema de formas alternativas à aula expositiva tradicional, por exemplo (adapte ao tema e ano/série informados):
            - Aula prática/experimental (uso de materiais concretos, experimentos, manipuláveis).
            - Metodologia ativa (sala de aula invertida, aprendizagem baseada em problemas/projetos, gamificação).
            - Atividade em grupo/colaborativa (debate, júri simulado, oficina, estudo de caso).
            - Uso de tecnologia/recursos digitais (aplicativos, vídeos, simuladores, jogos educativos).
            - Conexão com o cotidiano/comunidade local (saída de campo, entrevista, estudo do meio, quando aplicável ao contexto maranhense).
            Apresente cada sugestão em formato de lista <ul><li>, com um parágrafo curto (2-3 linhas) explicando como aplicá-la e qual habilidade/competência da BNCC ela reforça.

            SEÇÃO FINAL OBRIGATÓRIA — REFERÊNCIAS:
            Ao final do documento, após todo o conteúdo pedagógico, inclua uma seção <h5>Referências</h5> contendo:
            1. As referências normativas/legais utilizadas, no formato ABNC simplificado, por exemplo:
               BRASIL. Ministério da Educação. Base Nacional Comum Curricular (BNCC). Brasília: MEC, 2018.
               BRASIL. Lei nº 9.394, de 20 de dezembro de 1996. Lei de Diretrizes e Bases da Educação Nacional (LDB). Brasília, 1996.
               MARANHÃO. Secretaria de Estado da Educação. Documento Curricular do Território Maranhense (DCTMA). São Luís, [ano de publicação mais recente conhecido].
            2. Quaisquer referências bibliográficas pedagógicas adicionais (autores, teóricos ou materiais didáticos) efetivamente utilizados como base conceitual para o conteúdo gerado, também em formato ABNT simplificado, listadas em <ul><li>.
            3. Não invente nomes de autores ou obras específicas que não sejam amplamente reconhecidas na área; se não houver referência bibliográfica adicional além das normativas, inclua apenas as normativas.
            """
        else:
            prompt += f"\nEstruture o documento de forma oficial e profissional com cabeçalhos h4, h5, parágrafos bem espaçados e listas dinâmicas."

    # 3. CADEIA DE PROVEDORES DE IA — fallback automático entre modelos e serviços.
    # Se o Gemini (principal) estiver sobrecarregado (503) ou no limite (429) após
    # as tentativas, o sistema cai para o próximo da lista — incluindo, por último,
    # o Mistral como reforço gratuito extra — antes de exibir o Modo de Segurança.
    if quantidade_esperada is not None:
        quantidade_esperada = int(quantidade_esperada)
        prompt += (
            f'\nGere exatamente {quantidade_esperada} questões ou itens numerados no total. '
            'Use um <div class="questao-item"> por item, sem aninhar esses blocos. '
            'Não use essa classe em instruções, gabarito, exemplos ou comentários.'
            ' Em cada questão discursiva, inclua data-linhas no próprio div.questao-item, com '
            'o número inteiro de linhas adequado à resposta esperada: 2 ou 3 para respostas breves, '
            '4 a 6 para explicação ou justificativa e 7 a 12 para análise, comparação ou argumentação. '
            'Em questões exclusivamente objetivas ou de marcar, use data-linhas="0". '
            'Não escreva a resposta no corpo nem use sublinhados ou divs vazias para as linhas; o sistema as insere.'
        )

    payload_gemini = {"contents": [{"parts": [{"text": prompt}]}]}
    headers_gemini = {'Content-Type': 'application/json', 'x-goog-api-key': chave_limpa}

    mistral_chave_limpa = MISTRAL_API_KEY.replace("[", "").replace("]", "").replace("'", "").replace('"', "").strip()
    payload_mistral = {
        "model": "mistral-small-latest",
        "messages": [{"role": "user", "content": prompt}]
    }
    headers_mistral = {
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {mistral_chave_limpa}'
    }

    def _extrair_texto_gemini(resultado):
        partes = resultado['candidates'][0]['content']['parts']
        return ''.join(parte.get('text', '') for parte in partes if not parte.get('thought'))

    def _extrair_texto_mistral(resultado):
        return resultado['choices'][0]['message']['content']

    PROVEDORES_EM_CASCATA = [
        {
            "nome": "gemini-3.5-flash",
            "url": f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash:generateContent",
            "headers": headers_gemini, "payload": payload_gemini,
            "extrair": _extrair_texto_gemini, "ativo": bool(chave_limpa),
        },
        {
            "nome": "gemini-3.5-flash-lite",
            "url": f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent",
            "headers": headers_gemini, "payload": payload_gemini,
            "extrair": _extrair_texto_gemini, "ativo": bool(chave_limpa),
        },
        {
            "nome": "mistral-small-latest",
            "url": "https://api.mistral.ai/v1/chat/completions",
            "headers": headers_mistral, "payload": payload_mistral,
            "extrair": _extrair_texto_mistral, "ativo": bool(mistral_chave_limpa),
        },
    ]

    MAX_TENTATIVAS_POR_PROVEDOR = 2
    prazo = time.monotonic() + 100
    falhas = []
    quantidade_incorreta = False

    for provedor in PROVEDORES_EM_CASCATA:
        if not provedor["ativo"]:
            continue  # chave não configurada para este provedor -> pula direto para o próximo

        for tentativa in range(1, MAX_TENTATIVAS_POR_PROVEDOR + 1):
            tempo_restante = prazo - time.monotonic()
            if tempo_restante <= 2:
                break
            _inicio_requisicao = time.time()
            try:
                response = requests.post(
                    provedor["url"], headers=provedor["headers"], json=provedor["payload"], timeout=(5, min(35, tempo_restante - 2))
                )
                _duracao_ms = int((time.time() - _inicio_requisicao) * 1000)

                if response.status_code == 200:
                    resultado = response.json()

                    # Consumo de tokens — captura de forma tolerante, cada provedor expõe
                    # esse dado num formato diferente (ou pode nem enviar).
                    tokens_entrada = tokens_saida = None
                    try:
                        if 'usageMetadata' in resultado:  # formato Gemini
                            tokens_entrada = resultado['usageMetadata'].get('promptTokenCount')
                            tokens_saida = resultado['usageMetadata'].get('candidatesTokenCount')
                        elif 'usage' in resultado:  # formato Mistral (compatível OpenAI)
                            tokens_entrada = resultado['usage'].get('prompt_tokens')
                            tokens_saida = resultado['usage'].get('completion_tokens')
                    except Exception:
                        pass

                    texto_gerado = provedor["extrair"](resultado)
                    texto_gerado = texto_gerado.replace("```html", "").replace("```", "").strip()
                    texto_gerado = sanitizar_saida_html(texto_gerado)
                    # Substitui o marcador pelo texto oficial fixo das Competências Gerais da Educação Básica
                    if '<!--COMPETENCIAS_GERAIS_AQUI-->' in texto_gerado:
                        texto_gerado = texto_gerado.replace('<!--COMPETENCIAS_GERAIS_AQUI-->', montar_html_competencias_gerais())

                    info_pedagogica = ''
                    eh_avaliacao = tipo_modulo in ('Gerador de Provas', 'Simulados')
                    parte_info = ''
                    if eh_avaliacao:
                        texto_gerado, _, parte_info = texto_gerado.partition('<!--INFO_PEDAGOGICA-->')
                    texto_gerado = sanitizar_html_seguro(texto_gerado)

                    if quantidade_esperada is not None:
                        itens = BeautifulSoup(texto_gerado, 'html.parser').select('div.questao-item')
                        if len(itens) != quantidade_esperada:
                            quantidade_incorreta = True
                            falhas.append((provedor['nome'], f"questões {len(itens)}/{quantidade_esperada}"))
                            registrar_requisicao_ia(tipo_modulo, provedor['nome'], False, _duracao_ms)
                            continue

                    if eh_avaliacao:
                        texto_gerado, gabarito_extraido = montar_prova_duas_colunas(texto_gerado)
                        bloco_gabarito_tela = f'<div class="gabarito-tela">{gabarito_extraido}</div>' if gabarito_extraido else ''
                        info_pedagogica = bloco_gabarito_tela + sanitizar_html_seguro(parte_info.strip())
                    if not texto_gerado.strip():
                        raise ValueError('Resposta sem conteúdo utilizável')

                    registrar_requisicao_ia(tipo_modulo, provedor['nome'], True, _duracao_ms, tokens_entrada, tokens_saida)
                    return texto_gerado, info_pedagogica, True

                registrar_requisicao_ia(tipo_modulo, provedor['nome'], False, _duracao_ms)

                codigo = response.status_code
                if codigo == 400:
                    try:
                        erro_api = response.json().get('error', {})
                        if any(detalhe.get('reason') == 'API_KEY_INVALID'
                               for detalhe in erro_api.get('details', []) if isinstance(detalhe, dict)):
                            codigo = 'chave'
                    except (ValueError, AttributeError):
                        pass
                falhas.append((provedor['nome'], codigo))
                if codigo in (429, 502, 503, 504) and tentativa < MAX_TENTATIVAS_POR_PROVEDOR:
                    time.sleep(2 * tentativa)
                    continue
                break

            except Exception as erro:
                _duracao_ms = int((time.time() - _inicio_requisicao) * 1000)
                registrar_requisicao_ia(tipo_modulo, provedor['nome'], False, _duracao_ms)
                codigo = 'timeout' if isinstance(erro, requests.Timeout) else type(erro).__name__
                falhas.append((provedor['nome'], codigo))
                if tentativa < MAX_TENTATIVAS_POR_PROVEDOR:
                    time.sleep(2 * tentativa)
                    continue
                break

    resumo = '; '.join(f'{nome}: {codigo}' for nome, codigo in dict.fromkeys(falhas))
    registrar_erro(tipo_modulo, usuario_email, resumo or 'Nenhum provedor de IA configurado.', nivel='atencao')
    if quantidade_incorreta:
        return f'A IA não conseguiu entregar as {quantidade_esperada} questões solicitadas. Tente gerar novamente.', '', False
    return obter_fallback_pedagogico(falhas), '', False

# =====================================================================
# EXPORTAÇÃO — DOCX e PDF (preservando cabeçalhos, tabelas, listas, negrito)
# =====================================================================
def _definir_colunas_secao(section, num_colunas):
    """Configura o número de colunas (estilo jornal) de uma seção do Word via XML."""
    sectPr = section._sectPr
    cols = sectPr.find(qn('w:cols'))
    if cols is None:
        cols = OxmlElement('w:cols')
        sectPr.append(cols)
    cols.set(qn('w:num'), str(num_colunas))
    cols.set(qn('w:space'), '480')

def _sombrear(elemento, cor):
    sombra = OxmlElement('w:shd')
    sombra.set(qn('w:fill'), cor)
    elemento.append(sombra)


def _formatar_selo(run):
    run.bold = True
    run.font.name = 'Arial'
    run.font.size = Pt(9)
    run.font.color.rgb = RGBColor.from_string('FFFFFF')
    _sombrear(run._element.get_or_add_rPr(), '17265A')


def _cabecalho_word(documento, dados):
    largura_logo = 31 if dados['logo'] else 0
    largura_nota = 25 if dados['nota'] else 0
    colunas = ([largura_logo] if largura_logo else []) + [180 - largura_logo - largura_nota]
    if largura_nota:
        colunas.append(largura_nota)
    tabela = documento.add_table(rows=2, cols=len(colunas))
    tabela.style = 'Table Grid'
    tabela.autofit = False
    for linha, altura in zip(tabela.rows, (31, 22 if dados['avaliacao'] else 9)):
        linha.height = Mm(altura)
        linha.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
    for coluna, largura in zip(tabela.columns, colunas):
        coluna.width = Mm(largura)
        for celula in coluna.cells:
            celula.width = Mm(largura)
            celula.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    bordas = OxmlElement('w:tblBorders')
    for lado in ('top', 'left', 'bottom', 'right', 'insideH', 'insideV'):
        borda = OxmlElement(f'w:{lado}')
        borda.set(qn('w:val'), 'single')
        borda.set(qn('w:sz'), '24' if lado == 'top' else '8')
        borda.set(qn('w:color'), '17265A' if lado == 'top' else 'C89B42')
        bordas.append(borda)
    tabela._tbl.tblPr.append(bordas)
    if largura_logo:
        p = tabela.cell(0, 0).paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.add_run().add_picture(BytesIO(base64.b64decode(dados['logo'])), width=Mm(24))
    identidade = tabela.cell(0, bool(largura_logo)).paragraphs[0]
    identidade.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for texto, tamanho, cor in [
        (dados['escola'].upper(), 9, '17265A'),
        (dados['titulo'], 19, '17265A'),
        (dados['subtitulo'].upper(), 8, '805B13'),
    ]:
        if texto:
            run = identidade.add_run(texto)
            run.bold = True
            run.font.size = Pt(tamanho)
            run.font.color.rgb = RGBColor.from_string(cor)
            run.add_break()
    if largura_nota:
        nota = tabela.cell(0, len(colunas) - 1)
        nota.text = dados['nota'].upper()
        nota.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        _sombrear(nota._tc.get_or_add_tcPr(), 'FAF2DF')
    ficha = tabela.cell(1, 0).merge(tabela.cell(1, len(colunas) - 1)) if len(colunas) > 1 else tabela.cell(1, 0)
    _sombrear(ficha._tc.get_or_add_tcPr(), 'EDF1FB')
    linhas = []
    if dados['avaliacao']:
        linhas.append('Aluno(a): ______________________________________________________________')
    linhas.append('    •    '.join(f'{rotulo}: {dados[chave]}' for rotulo, chave in
        [('Professor(a)', 'professor'), ('Disciplina', 'disciplina'), ('Ano/Série', 'ano')] if dados[chave]))
    if dados['avaliacao']:
        linhas.append('Data: ___ / ___ / ______    •    Turma: __________')
    ficha.text = '\n'.join(filter(None, linhas))
    for p in ficha.paragraphs:
        for run in p.runs:
            run.font.size = Pt(9)


def _dividir_corpo_documento(html, tipo_modulo):
    soup = BeautifulSoup(estilizar_questoes(html, com_respostas=tipo_modulo in MODULOS_QUESTOES), 'html.parser')
    instrucoes = soup.select_one('.instrucoes-simulado')
    return (str(instrucoes.extract()) if instrucoes else ''), soup


def gerar_docx(titulo, escola, professor, html_conteudo, tipo_modulo='', disciplina='', ano='', logo='', colunas=2):
    documento = Document()
    secao = documento.sections[0]
    secao.page_width, secao.page_height = Mm(210), Mm(297)
    secao.left_margin = secao.right_margin = Mm(15)
    secao.top_margin, secao.bottom_margin = Mm(12), Mm(13)
    moldura = OxmlElement('w:pgBorders')
    moldura.set(qn('w:offsetFrom'), 'page')
    for lado in ('top', 'left', 'bottom', 'right'):
        borda = OxmlElement(f'w:{lado}')
        borda.set(qn('w:val'), 'double')
        borda.set(qn('w:sz'), '24')
        borda.set(qn('w:space'), '12')
        borda.set(qn('w:color'), '17265A' if lado in ('top', 'bottom') else 'C89B42')
        moldura.append(borda)
    secao._sectPr.insert_element_before(moldura, 'w:lnNumType', 'w:pgNumType', 'w:cols', 'w:docGrid')
    normal = documento.styles['Normal']
    normal.font.name = 'Georgia'
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor.from_string('17265A')
    normal.paragraph_format.space_after = Pt(4)
    for n in range(1, 7):
        estilo = documento.styles[f'Heading {n}']
        estilo.font.name = 'Georgia'
        estilo.font.color.rgb = RGBColor.from_string('17265A')
    rodape = secao.footer.paragraphs[0]
    rodape.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    rodape.add_run('Página ').font.size = Pt(8)
    campo = OxmlElement('w:fldSimple')
    campo.set(qn('w:instr'), 'PAGE')
    rodape._p.append(campo)
    _cabecalho_word(documento, dados_cabecalho(titulo, escola, professor, tipo_modulo, disciplina, ano, logo))

    instrucoes, corpo = _dividir_corpo_documento(html_conteudo, tipo_modulo)
    conversor = HtmlToDocx()
    if instrucoes:
        faixa = documento.add_table(rows=1, cols=1)
        faixa.rows[0].height = Mm(13)
        faixa.rows[0].height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST
        instrucoes_word = faixa.cell(0, 0)
        instrucoes_word.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        instrucoes_word.text = BeautifulSoup(instrucoes, 'html.parser').get_text(' ', strip=True)
        _sombrear(instrucoes_word._tc.get_or_add_tcPr(), 'FAF2DF')

    if colunas == 2 and tipo_modulo in MODULOS_QUESTOES and corpo.select_one('.questao-item'):
        secao_questoes = documento.add_section(WD_SECTION.CONTINUOUS)
        _definir_colunas_secao(secao_questoes, 2)
        secao_questoes._sectPr.find(qn('w:cols')).set(qn('w:sep'), '1')
    for selo in corpo.select('.documento-numero, .documento-alternativa'):
        selo.replace_with(f' ⟦{selo.get_text()}⟧ ')
    for linha in corpo.select('.linha-resposta'):
        linha.string = '⟦LINHA⟧'
    for item in corpo.select('.questao-item'):
        linhas = item.select('.linha-resposta')
        for linha in linhas:
            linha.extract()
        if not item.find(['div', 'p', 'ul', 'ol', 'table']):
            item.name = 'p'
            item.insert_after(*linhas)
        else:
            item.insert_before(corpo.new_tag('p'))
            item.extend(linhas)
    inicio = len(documento.paragraphs)
    conversor.add_html_to_document(str(corpo), documento)
    paragrafos = documento.paragraphs[inicio:]
    if tipo_modulo in MODULOS_QUESTOES and paragrafos and not paragrafos[0]._p.xpath('./w:r | ./w:hyperlink'):
        primeiro = paragrafos.pop(0)._p
        primeiro.getparent().remove(primeiro)
    for indice, paragrafo in enumerate(paragrafos):
        if paragrafo.text.strip() == '⟦LINHA⟧':
            paragrafo.text = '\u00a0'
            formato = paragrafo.paragraph_format
            formato.line_spacing = Pt(15)
            formato.space_before = Pt(0)
            formato.keep_with_next = (
                indice + 1 < len(paragrafos) and paragrafos[indice + 1].text.strip() == '⟦LINHA⟧'
            )
            formato.space_after = Pt(0 if formato.keep_with_next else 7)
            if indice:
                paragrafos[indice - 1].paragraph_format.keep_with_next = True
            bordas = OxmlElement('w:pBdr')
            for posicao in ('bottom', 'between'):
                borda = OxmlElement(f'w:{posicao}')
                borda.set(qn('w:val'), 'single')
                borda.set(qn('w:sz'), '5')
                borda.set(qn('w:color'), '8295B5')
                bordas.append(borda)
            paragrafo._p.get_or_add_pPr().append(bordas)
            continue
        if re.match(r'^\s*⟦\d{1,3}⟧', paragrafo.text):
            paragrafo.paragraph_format.keep_together = True
            paragrafo.paragraph_format.space_after = Pt(8)
            bordas = OxmlElement('w:pBdr')
            borda = OxmlElement('w:bottom')
            borda.set(qn('w:val'), 'single')
            borda.set(qn('w:sz'), '5')
            borda.set(qn('w:space'), '4')
            borda.set(qn('w:color'), 'C89B42')
            bordas.append(borda)
            paragrafo._p.get_or_add_pPr().append(bordas)
        for run in list(paragrafo.runs):
            partes = re.split(r'⟦([0-9]{1,3}|[A-E])⟧', run.text)
            if len(partes) == 1:
                continue
            run.text = partes[0]
            anterior = run._element
            for i, parte in enumerate(partes[1:], 1):
                novo = paragrafo.add_run(f' {parte} ' if i % 2 else parte)
                novo.bold = run.bold
                if i % 2:
                    _formatar_selo(novo)
                anterior.addnext(novo._element)
                anterior = novo._element

    buffer = BytesIO()
    documento.save(buffer)
    buffer.seek(0)
    return buffer


def gerar_pdf(titulo, escola, professor, html_conteudo, tipo_modulo='', disciplina='', ano='', logo='', colunas=2):
    dados = dados_cabecalho(titulo, escola, professor, tipo_modulo, disciplina, ano, logo)
    instrucoes, corpo = _dividir_corpo_documento(html_conteudo, tipo_modulo)
    duas_colunas = colunas == 2 and tipo_modulo in MODULOS_QUESTOES and corpo.select_one('.questao-item') is not None
    return _render_documento_pdf(dados, str(corpo), instrucoes, duas_colunas)


def _render_documento_pdf(cabecalho, corpo, instrucoes='', duas_colunas=False):
    texto_instrucoes = BeautifulSoup(instrucoes, 'html.parser').get_text(' ', strip=True)
    quebras = sum(max(0, (len(cabecalho[chave]) - 1) // limite) for chave, limite in
                  [('escola', 65), ('titulo', 36), ('subtitulo', 68), ('professor', 48), ('disciplina', 30)])
    topo_corpo = (213 if cabecalho['avaliacao'] else 160) + min(90, quebras * 12)
    if cabecalho['logo']:
        topo_corpo += 10
    if instrucoes:
        topo_corpo += 38 + min(50, len(texto_instrucoes) // 105 * 11)
    html = render_template('documento_pdf.html', cabecalho=cabecalho, corpo=corpo,
                           instrucoes=instrucoes, duas_colunas=duas_colunas, topo_corpo=topo_corpo)
    buffer = BytesIO()
    resultado = pisa.CreatePDF(src=html, dest=buffer, encoding='utf-8')
    if resultado.err:
        raise ValueError('Falha ao montar o PDF.')
    buffer.seek(0)
    documento = PdfWriter(clone_from=buffer)
    fundos = {}
    for pagina in documento.pages:
        tamanho = (float(pagina.mediabox.width), float(pagina.mediabox.height))
        if tamanho not in fundos:
            largura, altura = tamanho
            camada = BytesIO()
            pagina_moldura = canvas.Canvas(camada, pagesize=tamanho)
            pagina_moldura.setFillColor('#17265A')
            for x, y, w, h in ((4, 4, 7, altura - 8), (largura - 11, 4, 7, altura - 8),
                               (4, altura - 16, largura - 8, 12), (4, 4, largura - 8, 8)):
                pagina_moldura.rect(x, y, w, h, fill=1, stroke=0)
            pagina_moldura.setStrokeColor('#C89B42')
            pagina_moldura.setLineWidth(1.6)
            pagina_moldura.rect(11, 12, largura - 22, altura - 28, fill=0)
            pagina_moldura.save()
            camada.seek(0)
            fundos[tamanho] = PdfReader(camada).pages[0]
        pagina.merge_page(fundos[tamanho])
    saida = BytesIO()
    documento.write(saida)
    saida.seek(0)
    return saida


# =====================================================================
# INICIALIZAÇÃO DO BANCO DE DADOS (SQLite)
# =====================================================================
def init_db():
    conn = conectar(DATABASE_PATH, inicializacao=True)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            escola TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            senha TEXT NOT NULL
        )
    ''')
    # Histórico + Biblioteca (favoritos) de materiais gerados
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS materiais (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_email TEXT NOT NULL,
            tipo_modulo TEXT,
            titulo TEXT,
            disciplina TEXT,
            ano TEXT,
            conteudo_html TEXT,
            favorito INTEGER DEFAULT 0,
            criado_em TEXT
        )
    ''')

    # Banco de Questões reutilizáveis
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS banco_questoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_email TEXT NOT NULL,
            ano TEXT,
            disciplina TEXT,
            conteudo TEXT,
            bncc TEXT,
            dificuldade TEXT,
            enunciado_html TEXT,
            criado_em TEXT
        )
    ''')

    # Migração segura: adiciona a coluna info_pedagogica se o banco já existia sem ela
    adicionar_coluna(conn, "ALTER TABLE materiais ADD COLUMN info_pedagogica TEXT")
    adicionar_coluna(conn, "ALTER TABLE materiais ADD COLUMN logo_escola TEXT")
    adicionar_coluna(conn, "ALTER TABLE materiais ADD COLUMN layout_colunas INTEGER")

    # -----------------------------------------------------------------
    # MIGRAÇÃO v2.0 — BIBLIOTECA 2.0 (pastas)
    # -----------------------------------------------------------------
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pastas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_email TEXT NOT NULL,
            nome TEXT NOT NULL,
            criado_em TEXT
        )
    ''')
    adicionar_coluna(conn, "ALTER TABLE materiais ADD COLUMN pasta_id INTEGER")

    # -----------------------------------------------------------------
    # MIGRAÇÃO v2.0 — FUNDAÇÃO (aditiva, nunca apaga dados existentes)
    # -----------------------------------------------------------------
    # 1. Novas colunas da tabela usuarios: papel de acesso, status da conta
    #    e timestamps de auditoria.
    migracoes_usuarios = [
        "ALTER TABLE usuarios ADD COLUMN role TEXT NOT NULL DEFAULT 'professor'",
        "ALTER TABLE usuarios ADD COLUMN ativo INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE usuarios ADD COLUMN created_at TEXT",
        "ALTER TABLE usuarios ADD COLUMN updated_at TEXT",
    ]
    for comando in migracoes_usuarios:
        adicionar_coluna(conn, comando)

    agora = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    # Preenche created_at/updated_at só onde ainda estiver vazio (contas antigas
    # que não tinham essas colunas), sem sobrescrever contas já migradas.
    cursor.execute("UPDATE usuarios SET created_at = ? WHERE created_at IS NULL OR created_at = ''", (agora,))
    cursor.execute("UPDATE usuarios SET updated_at = ? WHERE updated_at IS NULL OR updated_at = ''", (agora,))

    # 3. Migração de senhas em texto puro para hash seguro (werkzeug/pbkdf2).
    #    Identifica linhas cuja senha ainda NÃO está em formato de hash
    #    (hashes do werkzeug sempre começam com "pbkdf2:" ou "scrypt:") e
    #    converte em texto para hash, sem exigir que o professor troque a
    #    senha ou faça novo cadastro.
    cursor.execute("SELECT id, senha FROM usuarios")
    for usuario_id, senha_atual in cursor.fetchall():
        if senha_atual and not (senha_atual.startswith('pbkdf2:') or senha_atual.startswith('scrypt:')):
            cursor.execute(
                "UPDATE usuarios SET senha = ? WHERE id = ?",
                (generate_password_hash(senha_atual), usuario_id)
            )

    # Retira de circulação a conta semente antiga se ainda usar a senha pública
    # "123456". A conta é desativada e preservada para eventual recuperação manual.
    cursor.execute(
        "SELECT id, senha FROM usuarios WHERE LOWER(email) = ?",
        ("samuel.ssousa1506@gmail.com",),
    )
    for usuario_id, senha_atual in cursor.fetchall():
        senha_padrao = senha_atual == "123456"
        if not senha_padrao and senha_atual and senha_atual.startswith(("pbkdf2:", "scrypt:")):
            try:
                senha_padrao = check_password_hash(senha_atual, "123456")
            except (ValueError, TypeError):
                senha_padrao = False
        if senha_padrao:
            cursor.execute(
                "UPDATE usuarios SET senha = ?, role = 'professor', ativo = 0 WHERE id = ?",
                (generate_password_hash(os.urandom(32).hex()), usuario_id),
            )

    # A conta de desenvolvedor é provisionada apenas com credenciais de ambiente.
    # Isso evita credenciais padrão e não eleva contas por um e-mail fixo no código.
    email_desenvolvedor = os.environ.get("DEVELOPER_EMAIL", "").strip().lower()
    senha_desenvolvedor = os.environ.get("DEVELOPER_PASSWORD", "").strip()
    if bool(email_desenvolvedor) != bool(senha_desenvolvedor):
        conn.close()
        raise RuntimeError("Configure DEVELOPER_EMAIL e DEVELOPER_PASSWORD juntos.")
    if email_desenvolvedor:
        if len(senha_desenvolvedor) < 12:
            conn.close()
            raise RuntimeError("DEVELOPER_PASSWORD deve ter pelo menos 12 caracteres.")
        nome_desenvolvedor = os.environ.get("DEVELOPER_NAME", "Desenvolvedor").strip() or "Desenvolvedor"
        escola_desenvolvedor = os.environ.get("DEVELOPER_SCHOOL", "Professor IA").strip() or "Professor IA"
        hash_desenvolvedor = generate_password_hash(senha_desenvolvedor)
        cursor.execute("SELECT id FROM usuarios WHERE LOWER(email) = ?", (email_desenvolvedor,))
        usuario_desenvolvedor = cursor.fetchone()
        if usuario_desenvolvedor:
            cursor.execute(
                "UPDATE usuarios SET nome = ?, escola = ?, senha = ?, role = 'desenvolvedor', ativo = 1, updated_at = ? WHERE id = ?",
                (nome_desenvolvedor, escola_desenvolvedor, hash_desenvolvedor, agora, usuario_desenvolvedor[0]),
            )
        else:
            cursor.execute(
                """
                INSERT INTO usuarios (nome, escola, email, senha, role, ativo, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'desenvolvedor', 1, ?, ?)
                """,
                (nome_desenvolvedor, escola_desenvolvedor, email_desenvolvedor,
                 hash_desenvolvedor, agora, agora),
            )

    # 3. Migração de senhas em texto puro para hash seguro (werkzeug/pbkdf2).
    #    Identifica linhas cuja senha ainda NÃO está em formato de hash
    #    (hashes do werkzeug sempre começam com "pbkdf2:" ou "scrypt:") e
    #    converte em texto para hash, sem exigir que o professor troque a
    #    senha ou faça novo cadastro.
    cursor.execute("SELECT id, senha FROM usuarios")
    for usuario_id, senha_atual in cursor.fetchall():
        if senha_atual and not (senha_atual.startswith('pbkdf2:') or senha_atual.startswith('scrypt:')):
            cursor.execute(
                "UPDATE usuarios SET senha = ? WHERE id = ?",
                (generate_password_hash(senha_atual), usuario_id)
            )

    conn.commit()
    conn.close()

init_db()

def init_db_dev():
    """Tabelas da Central de Desenvolvimento — separado de init_db() para deixar
    claro que são aditivas e específicas dessa área técnica, sem mexer no schema
    principal do sistema."""
    conn = conectar(DATABASE_PATH, inicializacao=True)
    cursor = conn.cursor()

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS system_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_email TEXT,
            nome_usuario TEXT,
            modulo TEXT,
            acao TEXT,
            detalhes TEXT,
            status TEXT DEFAULT 'sucesso',
            criado_em TEXT
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS system_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            modulo TEXT,
            usuario_email TEXT,
            mensagem TEXT,
            nivel TEXT DEFAULT 'aviso',
            status TEXT DEFAULT 'aberto',
            criado_em TEXT
        )
    ''')

    # --- Central de IA: prompts editáveis com versionamento ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS ai_prompts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            modulo_chave TEXT UNIQUE NOT NULL,
            nome_exibicao TEXT NOT NULL,
            template TEXT NOT NULL,
            variaveis_disponiveis TEXT,
            versao INTEGER NOT NULL DEFAULT 1,
            atualizado_em TEXT,
            atualizado_por TEXT
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS ai_prompt_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            modulo_chave TEXT NOT NULL,
            versao INTEGER NOT NULL,
            template TEXT NOT NULL,
            criado_em TEXT,
            criado_por TEXT
        )
    ''')

    # --- Central de IA: métricas reais de cada chamada à IA ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS ai_requisicoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            modulo TEXT,
            provedor TEXT,
            sucesso INTEGER,
            duracao_ms INTEGER,
            tokens_entrada INTEGER,
            tokens_saida INTEGER,
            criado_em TEXT
        )
    ''')

    # --- Gerenciador de Funcionalidades: liga/desliga global por módulo ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS feature_toggles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chave TEXT UNIQUE NOT NULL,
            nome_exibicao TEXT NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1,
            atualizado_em TEXT,
            atualizado_por TEXT
        )
    ''')

    # --- Feature Flags: liberação granular por público-alvo ---
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS feature_flags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chave TEXT UNIQUE NOT NULL,
            nome_exibicao TEXT NOT NULL,
            descricao TEXT,
            habilitado_desenvolvedor INTEGER NOT NULL DEFAULT 1,
            habilitado_beta INTEGER NOT NULL DEFAULT 0,
            habilitado_todos INTEGER NOT NULL DEFAULT 0,
            atualizado_em TEXT,
            atualizado_por TEXT
        )
    ''')

    # Marca de "professor beta" — usada pelas Feature Flags. A tela para o
    # Desenvolvedor escolher quais professores são beta fica pra fase de
    # Usuários e Permissões; por padrão ninguém é beta ainda.
    adicionar_coluna(conn, "ALTER TABLE usuarios ADD COLUMN beta_tester INTEGER NOT NULL DEFAULT 0")

    conn.commit()
    conn.close()

init_db_dev()

# =====================================================================
# GERENCIADOR DE FUNCIONALIDADES — liga/desliga global de módulos
# =====================================================================
# Lista dos módulos que podem ser desativados. Cobre os módulos de geração
# (chave = nome exibido em MODULOS) mais duas seções centrais que não passam
# por lá (Biblioteca e Banco de Questões).
FUNCIONALIDADES_CONTROLAVEIS = {cfg['nome']: cfg['nome'] for cfg in MODULOS.values()}
FUNCIONALIDADES_CONTROLAVEIS['Biblioteca'] = 'Biblioteca'
FUNCIONALIDADES_CONTROLAVEIS['Banco de Questões'] = 'Banco de Questões'

def _semear_feature_toggles():
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT chave FROM feature_toggles")
    existentes = {row[0] for row in cursor.fetchall()}
    agora = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    for chave in FUNCIONALIDADES_CONTROLAVEIS:
        if chave not in existentes:
            cursor.execute(
                "INSERT INTO feature_toggles (chave, nome_exibicao, ativo, atualizado_em, atualizado_por) VALUES (?, ?, 1, ?, ?) ON CONFLICT (chave) DO NOTHING",
                (chave, chave, agora, 'Sistema (padrão)')
            )
    conn.commit()
    conn.close()

_semear_feature_toggles()

def funcionalidade_esta_ativa(nome_modulo):
    """Checa se um módulo está ligado. Falha aberta com log silencioso
    (retorna True) só em erro genuíno de banco — nunca queremos derrubar o
    sistema inteiro por causa de uma checagem de feature toggle."""
    try:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT ativo FROM feature_toggles WHERE chave = ?", (nome_modulo,))
        row = cursor.fetchone()
        conn.close()
        if row is None:
            return True
        return bool(row[0])
    except Exception:
        return True

def obter_modulos_desativados():
    """Usado pelos templates para acinzentar módulos desligados no menu."""
    try:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT chave FROM feature_toggles WHERE ativo = 0")
        desativados = {row[0] for row in cursor.fetchall()}
        conn.close()
        return desativados
    except Exception:
        return set()

# =====================================================================
# FEATURE FLAGS — liberação granular por público-alvo
# =====================================================================
FEATURE_FLAGS_PADRAO = {
    'sequencia_didatica_beta': {
        'nome_exibicao': 'Sequência Didática',
        'descricao': 'Módulo de geração de sequências didáticas completas com IA.',
    },
}

def _semear_feature_flags():
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT chave FROM feature_flags")
    existentes = {row[0] for row in cursor.fetchall()}
    agora = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    for chave, cfg in FEATURE_FLAGS_PADRAO.items():
        if chave not in existentes:
            # Já liberado para todo mundo por padrão, pois o módulo já está em produção —
            # a flag existe para permitir restringir de volta se necessário, não para
            # esconder algo que os professores já usam.
            cursor.execute('''
                INSERT INTO feature_flags (chave, nome_exibicao, descricao, habilitado_desenvolvedor, habilitado_beta, habilitado_todos, atualizado_em, atualizado_por)
                VALUES (?, ?, ?, 1, 1, 1, ?, ?) ON CONFLICT (chave) DO NOTHING
            ''', (chave, cfg['nome_exibicao'], cfg['descricao'], agora, 'Sistema (padrão)'))
    conn.commit()
    conn.close()

_semear_feature_flags()

def usuario_tem_acesso_flag(chave_flag):
    """True se a flag não existir (feature normal, sem controle), ou se o
    usuário logado se enquadrar em algum público habilitado para ela."""
    try:
        conn = conectar(DATABASE_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM feature_flags WHERE chave = ?", (chave_flag,))
        flag = cursor.fetchone()
        conn.close()
        if not flag:
            return True

        role = session.get('user_role', 'professor')
        if role == 'desenvolvedor':
            return bool(flag['habilitado_desenvolvedor'])
        if flag['habilitado_todos']:
            return True
        if flag['habilitado_beta']:
            email = session.get('user_email', '')
            if email:
                conn = conectar(DATABASE_PATH)
                cursor = conn.cursor()
                cursor.execute("SELECT beta_tester FROM usuarios WHERE email = ?", (email,))
                row = cursor.fetchone()
                conn.close()
                if row and row[0]:
                    return True
        return False
    except Exception:
        return True

# =====================================================================
# CENTRAL DE IA — renderização segura de prompts editáveis (sandbox)
# =====================================================================
# Os prompts de alguns módulos passam a ser editáveis pelo Desenvolvedor via
# interface, guardados no banco (ai_prompts). Para permitir edição com
# segurança — sem abrir brecha de execução de código — a renderização usa o
# SandboxedEnvironment do Jinja2: permite {{ variavel }}, {% if %} e {% for %}
# de verdade, mas bloqueia acesso a atributos internos perigosos
# (__class__, __globals__, etc.) mesmo que alguém tente inserir isso no texto
# do prompt. StrictUndefined faz uma variável não informada estourar erro
# claro em vez de silenciosamente virar texto vazio ou quebrado.
_jinja_sandbox = SandboxedEnvironment(undefined=StrictUndefined)

def renderizar_prompt(template_texto, contexto):
    modelo = _jinja_sandbox.from_string(template_texto)
    return modelo.render(**contexto)

def validar_prompt_template(template_texto, contexto_exemplo):
    """Tenta renderizar com dados de exemplo ANTES de salvar. Se der erro,
    a interface recusa o salvamento e mostra a mensagem exata — evita que um
    prompt quebrado vá para produção e falhe pros professores só na hora real
    de gerar um material."""
    try:
        renderizar_prompt(template_texto, contexto_exemplo)
        return True, ""
    except TemplateSyntaxError as e:
        return False, f"Erro de sintaxe no template: {e}"
    except UndefinedError as e:
        return False, f"Variável usada no prompt mas não disponível: {e}"
    except Exception as e:
        return False, f"Erro ao validar o template: {e}"

def registrar_requisicao_ia(modulo, provedor, sucesso, duracao_ms, tokens_entrada=None, tokens_saida=None):
    try:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO ai_requisicoes (modulo, provedor, sucesso, duracao_ms, tokens_entrada, tokens_saida, criado_em)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (modulo, provedor, 1 if sucesso else 0, duracao_ms, tokens_entrada, tokens_saida, datetime.now().strftime('%d/%m/%Y %H:%M:%S')))
        conn.commit()
        conn.close()
    except Exception:
        pass

# Contexto de exemplo usado para validar qualquer prompt antes de salvar —
# cobre o superconjunto de variáveis usadas pelos módulos já migrados.
CONTEXTO_EXEMPLO_VALIDACAO = {
    'tema': 'Fotossíntese', 'disciplina': 'Ciências', 'ano': '7º ano', 'bncc': 'EF07CI08',
    'nivel': 'Médio', 'regras_formato': '[regras de formatação HTML]',
    'qtd_questoes': '10', 'tipo_prova': 'Múltipla Escolha',
    'quantidade_aulas': '5', 'qtd_aulas': 5, 'duracao_aula': '50 minutos',
    'objetivo_geral_informado': '', 'objetivos_especificos': '', 'perfil_turma': '',
    'dificuldades_turma': '', 'recursos_disponiveis': '', 'metodologia_preferida': '',
    'nome_professor': 'Professor(a) Exemplo', 'nome_escola': 'Escola Exemplo',
}

# Definição dos módulos migrados para o sistema de prompts editáveis, com as
# variáveis que cada um disponibiliza (mostrado na tela de edição) e o
# template padrão de fábrica — usado apenas para semear o banco na primeira
# vez; depois disso, quem manda é o que está salvo em ai_prompts.
PROMPTS_PADRAO_FABRICA = {
    'duvidas': {
        'nome_exibicao': 'Tira-Dúvidas com IA',
        'variaveis': ['tema', 'regras_formato'],
        'template': """Você é um Consultor Jurídico-Pedagógico especialista e expert em Legislação Educacional Brasileira.
Responda com total precisão técnica fundamentando-se OBRIGATORIAMENTE em: BNCC (Base Nacional Comum Curricular), LDB (Lei nº 9.394/96), DCTMA (Documento Curricular do Território Maranhense) e, quando pertinente, na Seção da Educação da Constituição Federal.
Sempre que citar um desses documentos, indique de forma explícita o artigo, competência ou eixo correspondente.
Dúvida ou Consulta do Professor: "{{ tema }}"
{{ regras_formato }}"""
    },
    'avaliacoes': {
        'nome_exibicao': 'Gerador de Provas',
        'variaveis': ['tema', 'disciplina', 'ano', 'regras_formato', 'qtd_questoes', 'tipo_prova', 'bncc', 'nivel'],
        'template': """Atue como um Especialista em Avaliação Pedagógica, com domínio profundo da BNCC, da LDB (Lei nº 9.394/96) e do DCTMA (Documento Curricular do Território Maranhense).
Gere uma PROVA/AVALIAÇÃO completa sobre o tema "{{ tema }}", disciplina "{{ disciplina }}", ano/série "{{ ano }}".
NÃO gere nenhum cabeçalho com nome de escola, professor, aluno ou data — isso já é adicionado automaticamente pelo sistema.

{{ regras_formato }}

SUA RESPOSTA DEVE TER DUAS PARTES, NESTA ORDEM, SEPARADAS PELO MARCADOR LITERAL EXATO <!--INFO_PEDAGOGICA--> (sem nenhum texto ao redor do marcador):

============ PARTE 1 — A PROVA EM SI (vai para o documento impresso/exportado) ============
1. Gere exatamente {{ qtd_questoes }} questões no formato de aplicação: {{ tipo_prova }}.
2. Cada questão DEVE estar envolvida em <div class="questao-item">...</div> (uma div por questão, isso é obrigatório para a diagramação em colunas).
3. Utilize estritamente numeração sequencial de dois dígitos seguida de ponto (Exemplo: 01., 02., 03.).
4. Sempre inclua a diretriz BNCC entre parênteses logo após o número. Exemplo: '01. (EF09MA02) '.
5. Todo o texto do enunciado da pergunta DEVE estar encapsulado dentro da tag HTML <strong>...</strong>.
6. Para questões objetivas, organize alternativas perfeitamente alinhadas verticalmente de a) até d) separadas por quebras de linha <br>.
7. Para questões discursivas, use data-linhas no bloco da questão, conforme a extensão da resposta esperada.
8. Após a última questão, inclua <div class="gabarito-prova"><h5>Gabarito</h5>[resposta correta de cada questão, apenas número + alternativa, de forma resumida]</div>.

============ PARTE 2 — INFORMAÇÕES PEDAGÓGICAS (fica visível só na tela do sistema, NUNCA é exportada/impressa) ============
Após o marcador <!--INFO_PEDAGOGICA-->, gere, cada uma como <h5>[Título]</h5>:
- Objetivos: o que se espera avaliar com esta prova.
- Competências e Habilidades da BNCC: competência(s) geral(is) e habilidade(s) específica(s) (código + descrição) trabalhadas, priorizando o código informado ({{ bncc if bncc else 'nenhum informado — selecione os mais adequados ao tema' }}).
- Fundamentação Legal: artigo pertinente da LDB (Lei 9.394/96) e eixo/orientação do DCTMA relacionados ao tema.
- Configuração Utilizada: resuma em lista os parâmetros desta prova — Disciplina: {{ disciplina }}; Ano/Série: {{ ano }}; Nível: {{ nivel }}; Formato: {{ tipo_prova }}; Quantidade de questões: {{ qtd_questoes }}.
- Metodologia de Aplicação: sugestões de como aplicar esta avaliação em sala (tempo sugerido, orientações antes da aplicação, critérios de correção)."""
    },
    'sequencia': {
        'nome_exibicao': 'Sequência Didática',
        'variaveis': ['tema', 'disciplina', 'ano', 'regras_formato', 'qtd_aulas', 'duracao_aula', 'bncc',
                      'nome_professor', 'nome_escola', 'objetivo_geral_informado', 'objetivos_especificos',
                      'perfil_turma', 'dificuldades_turma', 'recursos_disponiveis', 'metodologia_preferida'],
        'template': """Atue como um Especialista em Planejamento Pedagógico, com domínio profundo da BNCC (Base Nacional Comum Curricular), da LDB (Lei nº 9.394/96) e do DCTMA (Documento Curricular do Território Maranhense).
Gere uma SEQUÊNCIA DIDÁTICA completa sobre o tema "{{ tema }}", disciplina "{{ disciplina }}", ano/série "{{ ano }}", com exatamente {{ qtd_aulas }} aula(s).

{{ regras_formato }}
REGRA ADICIONAL CRÍTICA: Não gere você mesmo a seção "Competências Gerais da Educação Básica". No local exato indicado abaixo, insira apenas o marcador literal <!--COMPETENCIAS_GERAIS_AQUI--> (sem nenhum texto ao redor, sem tags H5, apenas o comentário HTML). Esse marcador será substituído automaticamente pelo sistema pelo texto oficial completo.

ESTRUTURA OBRIGATÓRIA DO DOCUMENTO, NESTA ORDEM EXATA, cada uma como <h5 class="doc-secao-titulo">[Título]</h5> seguida do conteúdo:

1. Identificação — em linhas rotuladas (<p><strong>RÓTULO:</strong> valor</p>): Disciplina: {{ disciplina }}; Ano/Série: {{ ano }}; Duração total: {{ qtd_aulas }} aula(s){% if duracao_aula %}, {{ duracao_aula }} cada{% endif %}; Professor(a): {{ nome_professor }}; Escola: {{ nome_escola }}.
2. Tema — apresente o tema "{{ tema }}" de forma clara, contextualizando sua relevância para o ano/série informado.
3. Justificativa — um parágrafo explicando por que este tema é importante para os alunos desta etapa, com base pedagógica.
4. Objetivo Geral — {% if objetivo_geral_informado %}considere o objetivo informado pelo professor: "{{ objetivo_geral_informado }}"{% else %}formule um objetivo geral claro e mensurável para a sequência{% endif %}.
5. Objetivos Específicos — lista <ul><li> com 3 a 6 objetivos específicos. {% if objetivos_especificos %}Considere os informados pelo professor: "{{ objetivos_especificos }}"{% else %}Elabore objetivos coerentes com o objetivo geral e o tema.{% endif %}
6. Habilidades BNCC — liste as habilidades da BNCC pertinentes (formato: código - descrição completa). Priorize o código informado pelo professor ({{ bncc if bncc else 'nenhum código específico informado — selecione os mais adequados ao tema e ano/série' }}).
7. Conteúdos — lista <ul><li> com os conteúdos conceituais, procedimentais e atitudinais trabalhados ao longo da sequência.
8. Metodologia — descreva a abordagem metodológica geral da sequência. {% if metodologia_preferida %}O professor indicou preferência por: "{{ metodologia_preferida }}"{% else %}Escolha uma abordagem ativa e adequada ao tema (ex: sala de aula invertida, aprendizagem baseada em problemas, rotação por estações).{% endif %}
9. Desenvolvimento Aula por Aula — use <div class="questao-item"> para cada aula (uma div por aula). Gere exatamente {{ qtd_aulas }} blocos, cada um no formato "<strong>Aula 1 — [nome curto da etapa, ex: Introdução]</strong>" seguido de um parágrafo descrevendo o que será feito naquela aula (atividades, tempo estimado, interação com os alunos). Distribua a progressão pedagógica de forma lógica ao longo das aulas (ex: introdução → desenvolvimento → prática → sistematização → avaliação, adaptando à quantidade de aulas informada).
10. Recursos — lista <ul><li> com os recursos didáticos necessários. {% if recursos_disponiveis %}O professor tem disponível: "{{ recursos_disponiveis }}"{% else %}Sugira recursos comuns e acessíveis à realidade escolar pública.{% endif %}
11. Avaliação — lista <ul><li> com os instrumentos e critérios de avaliação da aprendizagem ao longo da sequência.
12. Inclusão/Adaptações — sugestões de adaptação para alunos com dificuldades de aprendizagem ou necessidades específicas, SEM realizar qualquer diagnóstico médico ou clínico — trabalhe apenas com orientações pedagógicas gerais. {% if perfil_turma %}Perfil da turma informado pelo professor: "{{ perfil_turma }}".{% endif %} {% if dificuldades_turma %}Dificuldades observadas: "{{ dificuldades_turma }}".{% endif %}
13. Referências — em linhas simples (sem bullets), formato ABNT simplificado, citando BNCC (2018), a LDB (Lei nº 9.394/96) e, se pertinente, o DCTMA."""
    },
}

def obter_prompt_ativo(modulo_chave):
    """Busca o template ativo no banco. Se ainda não existir (primeira vez),
    semeia com o padrão de fábrica — nunca sobrescreve uma versão já salva."""
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM ai_prompts WHERE modulo_chave = ?", (modulo_chave,))
    row = cursor.fetchone()
    if row:
        conn.close()
        return row['template']

    padrao = PROMPTS_PADRAO_FABRICA.get(modulo_chave)
    if not padrao:
        conn.close()
        return None
    agora = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    cursor.execute('''
        INSERT INTO ai_prompts (modulo_chave, nome_exibicao, template, variaveis_disponiveis, versao, atualizado_em, atualizado_por)
        VALUES (?, ?, ?, ?, 1, ?, ?) ON CONFLICT (modulo_chave) DO NOTHING
    ''', (modulo_chave, padrao['nome_exibicao'], padrao['template'], ','.join(padrao['variaveis']), agora, 'Sistema (padrão de fábrica)'))
    if cursor.rowcount:
        cursor.execute('''
            INSERT INTO ai_prompt_versions (modulo_chave, versao, template, criado_em, criado_por)
            VALUES (?, 1, ?, ?, ?)
        ''', (modulo_chave, padrao['template'], agora, 'Sistema (padrão de fábrica)'))
    conn.commit()
    conn.close()
    return obter_prompt_ativo(modulo_chave)

def registrar_log(usuario_email, nome_usuario, modulo, acao, detalhes='', status='sucesso'):
    """Registra uma ação no histórico técnico (Logs do Sistema). Nunca deve
    derrubar a requisição principal caso o log falhe — por isso o try/except
    silencioso: perder um log é aceitável, quebrar a geração de um material
    para o professor não é."""
    try:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO system_logs (usuario_email, nome_usuario, modulo, acao, detalhes, status, criado_em)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (usuario_email, nome_usuario, modulo, acao, detalhes, status, datetime.now().strftime('%d/%m/%Y %H:%M:%S')))
        conn.commit()
        conn.close()
    except Exception:
        pass

def registrar_erro(modulo, usuario_email, mensagem, nivel='aviso'):
    """Registra uma falha na Central de Erros. nivel: 'info' | 'aviso' | 'atencao' | 'critico'."""
    try:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO system_errors (modulo, usuario_email, mensagem, nivel, status, criado_em)
            VALUES (?, ?, ?, ?, 'aberto', ?)
        ''', (modulo, usuario_email, mensagem, nivel, datetime.now().strftime('%d/%m/%Y %H:%M:%S')))
        conn.commit()
        conn.close()
    except Exception:
        pass

# =====================================================================
# CONTROLE DE ACESSO (RBAC) — decorators para proteger rotas
# =====================================================================
def requer_login(f):
    """Garante que a rota só é acessada por quem está logado. Substitui
    gradualmente as checagens `if not session.get('logged_in')` repetidas
    manualmente em cada rota; novas rotas devem usar este decorator."""
    @wraps(f)
    def decorada(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorada

def requer_desenvolvedor(f):
    """Protege as rotas da Central de Desenvolvimento no BACKEND (não apenas
    escondendo o menu na interface). Bloqueia com 403 qualquer usuário que não
    seja Desenvolvedor — inclusive um professor que tente acessar a URL
    diretamente. Desenvolvedor é o nível de acesso mais alto do sistema."""
    @wraps(f)
    def decorada(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login'))
        if session.get('user_role') != 'desenvolvedor':
            abort(403)
        return f(*args, **kwargs)
    return decorada

# =====================================================================
# ROTAS FLASK
# =====================================================================
@app.errorhandler(403)
def acesso_negado(e):
    return render_template(
        'erro_acesso.html',
        app_name="Professor IA",
        name=session.get('user_name', ''), school=session.get('user_school', '')
    ), 403

def executar_teste_laboratorio(modelo_escolhido, prompt_teste, temperatura, max_tokens):
    """Executa um teste isolado de prompt/modelo para o Laboratório do
    Desenvolvedor. NÃO grava nada em materiais, system_logs de professores ou
    ai_requisicoes — é uma chamada avulsa, fora do fluxo real de geração,
    justamente para não poluir métricas nem dados reais."""
    inicio = time.time()
    resultado = {
        'sucesso': False, 'texto_resposta': '', 'status_code': None, 'erro': None,
        'duracao_ms': None, 'modelo': modelo_escolhido, 'tokens_entrada': None, 'tokens_saida': None,
    }

    try:
        if modelo_escolhido.startswith('gemini'):
            chave_limpa = limpar_chave_gemini(GEMINI_API_KEY)
            if not chave_limpa:
                resultado['erro'] = "GEMINI_API_KEY não configurada."
                return resultado
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{modelo_escolhido}:generateContent"
            payload = {
                "contents": [{"parts": [{"text": prompt_teste}]}],
                "generationConfig": {"temperature": temperatura, "maxOutputTokens": max_tokens}
            }
            response = requests.post(url, headers={'Content-Type': 'application/json', 'x-goog-api-key': chave_limpa}, json=payload, timeout=60)
            resultado['status_code'] = response.status_code
            resultado['duracao_ms'] = int((time.time() - inicio) * 1000)
            if response.status_code == 200:
                corpo = response.json()
                resultado['texto_resposta'] = corpo['candidates'][0]['content']['parts'][0]['text']
                resultado['sucesso'] = True
                if 'usageMetadata' in corpo:
                    resultado['tokens_entrada'] = corpo['usageMetadata'].get('promptTokenCount')
                    resultado['tokens_saida'] = corpo['usageMetadata'].get('candidatesTokenCount')
            else:
                resultado['erro'] = f"O provedor respondeu com HTTP {response.status_code}."

        elif modelo_escolhido.startswith('mistral'):
            mistral_chave_limpa = MISTRAL_API_KEY.replace("[", "").replace("]", "").replace("'", "").replace('"', "").strip()
            if not mistral_chave_limpa:
                resultado['erro'] = "MISTRAL_API_KEY não configurada."
                return resultado
            url = "https://api.mistral.ai/v1/chat/completions"
            payload = {
                "model": modelo_escolhido, "messages": [{"role": "user", "content": prompt_teste}],
                "temperature": temperatura, "max_tokens": max_tokens
            }
            headers = {'Content-Type': 'application/json', 'Authorization': f'Bearer {mistral_chave_limpa}'}
            response = requests.post(url, headers=headers, json=payload, timeout=60)
            resultado['status_code'] = response.status_code
            resultado['duracao_ms'] = int((time.time() - inicio) * 1000)
            if response.status_code == 200:
                corpo = response.json()
                resultado['texto_resposta'] = corpo['choices'][0]['message']['content']
                resultado['sucesso'] = True
                if 'usage' in corpo:
                    resultado['tokens_entrada'] = corpo['usage'].get('prompt_tokens')
                    resultado['tokens_saida'] = corpo['usage'].get('completion_tokens')
            else:
                resultado['erro'] = f"O provedor respondeu com HTTP {response.status_code}."
        else:
            resultado['erro'] = f"Modelo desconhecido: {modelo_escolhido}"

    except Exception as e:
        resultado['duracao_ms'] = int((time.time() - inicio) * 1000)
        resultado['erro'] = f"Falha de conexão: {type(e).__name__}"

    return resultado

@app.route('/desenvolvedor/laboratorio', methods=['GET', 'POST'])
@requer_desenvolvedor
def dev_laboratorio():
    resultado = None
    prompt_enviado = ''
    modelo_selecionado = 'gemini-3.5-flash'
    temperatura = 1.0
    max_tokens = 2048

    if request.method == 'POST':
        modelo_selecionado = request.form.get('modelo', 'gemini-3.5-flash')
        prompt_enviado = request.form.get('prompt', '').strip()
        try:
            temperatura = max(0.0, min(float(request.form.get('temperatura', '1.0') or 1.0), 2.0))
        except ValueError:
            temperatura = 1.0
        try:
            max_tokens = max(64, min(int(request.form.get('max_tokens', '2048') or 2048), 8192))
        except ValueError:
            max_tokens = 2048

        if prompt_enviado:
            resultado = executar_teste_laboratorio(modelo_selecionado, prompt_enviado, temperatura, max_tokens)
            registrar_log(
                session.get('user_email', ''), session.get('user_name', ''), 'Laboratório',
                'Executou teste de prompt', detalhes=f"Modelo: {modelo_selecionado}",
                status='sucesso' if resultado['sucesso'] else 'erro'
            )

    return render_template(
        'dev_laboratorio.html', name=session.get('user_name', ''),
        resultado=resultado, prompt_enviado=prompt_enviado, modelo_selecionado=modelo_selecionado,
        temperatura=temperatura, max_tokens=max_tokens,
        gemini_configurado=bool(GEMINI_API_KEY), mistral_configurado=bool(MISTRAL_API_KEY),
    )

@app.route('/desenvolvedor/funcionalidades')
@requer_desenvolvedor
def dev_funcionalidades():
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM feature_toggles ORDER BY nome_exibicao")
    funcionalidades = cursor.fetchall()
    conn.close()
    return render_template('dev_funcionalidades.html', name=session.get('user_name', ''), funcionalidades=funcionalidades)

@app.route('/desenvolvedor/funcionalidades/<string:chave>/alternar', methods=['POST'])
@requer_desenvolvedor
def dev_alternar_funcionalidade(chave):
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT ativo, nome_exibicao FROM feature_toggles WHERE chave = ?", (chave,))
    row = cursor.fetchone()
    if row:
        novo_estado = 0 if row[0] else 1
        autor = session.get('user_name', 'Desenvolvedor')
        cursor.execute(
            "UPDATE feature_toggles SET ativo = ?, atualizado_em = ?, atualizado_por = ? WHERE chave = ?",
            (novo_estado, datetime.now().strftime('%d/%m/%Y %H:%M:%S'), autor, chave)
        )
        conn.commit()
        registrar_log(
            session.get('user_email', ''), autor, 'Gerenciador de Funcionalidades',
            f"{'Ativou' if novo_estado else 'Desativou'} o módulo {row[1]}",
        )
    conn.close()
    return redirect(url_for('dev_funcionalidades'))

@app.route('/desenvolvedor/feature-flags')
@requer_desenvolvedor
def dev_feature_flags():
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM feature_flags ORDER BY nome_exibicao")
    flags = cursor.fetchall()
    cursor.execute("SELECT COUNT(*) FROM usuarios WHERE beta_tester = 1")
    total_beta_testers = cursor.fetchone()[0]
    conn.close()
    return render_template('dev_feature_flags.html', name=session.get('user_name', ''), flags=flags, total_beta_testers=total_beta_testers)

@app.route('/desenvolvedor/feature-flags/<string:chave>/alternar', methods=['POST'])
@requer_desenvolvedor
def dev_alternar_feature_flag(chave):
    alvo = request.form.get('alvo', '')
    coluna = {'desenvolvedor': 'habilitado_desenvolvedor', 'beta': 'habilitado_beta', 'todos': 'habilitado_todos'}.get(alvo)
    if coluna:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute(f"SELECT {coluna}, nome_exibicao FROM feature_flags WHERE chave = ?", (chave,))
        row = cursor.fetchone()
        if row:
            novo_estado = 0 if row[0] else 1
            autor = session.get('user_name', 'Desenvolvedor')
            cursor.execute(
                f"UPDATE feature_flags SET {coluna} = ?, atualizado_em = ?, atualizado_por = ? WHERE chave = ?",
                (novo_estado, datetime.now().strftime('%d/%m/%Y %H:%M:%S'), autor, chave)
            )
            conn.commit()
            registrar_log(
                session.get('user_email', ''), autor, 'Feature Flags',
                f"{'Habilitou' if novo_estado else 'Desabilitou'} '{row[1]}' para o público: {alvo}",
            )
        conn.close()
    return redirect(url_for('dev_feature_flags'))

@app.route('/desenvolvedor')
@requer_desenvolvedor
def central_desenvolvimento():
    modulos = [
        {'nome': 'Dashboard Técnico', 'icone': 'fa-chart-line', 'descricao': 'Indicadores reais de uso, geração de materiais e status do sistema.', 'disponivel': True, 'url': url_for('dev_dashboard_tecnico')},
        {'nome': 'Laboratório', 'icone': 'fa-flask', 'descricao': 'Teste prompts e modelos de IA sem afetar dados reais dos professores.', 'disponivel': True, 'url': url_for('dev_laboratorio')},
        {'nome': 'Central de IA', 'icone': 'fa-robot', 'descricao': 'Status da API, métricas de uso e editor de prompts com versionamento.', 'disponivel': True, 'url': url_for('dev_central_ia')},
        {'nome': 'Gerenciador de Funcionalidades', 'icone': 'fa-toggle-on', 'descricao': 'Ative ou desative módulos do sistema para todos os professores.', 'disponivel': True, 'url': url_for('dev_funcionalidades')},
        {'nome': 'Logs do Sistema', 'icone': 'fa-scroll', 'descricao': 'Histórico de ações dos usuários, com filtros por data, módulo e status.', 'disponivel': True, 'url': url_for('dev_logs')},
        {'nome': 'Central de Erros', 'icone': 'fa-triangle-exclamation', 'descricao': 'Monitoramento de falhas do sistema, classificadas por gravidade.', 'disponivel': True, 'url': url_for('dev_erros')},
        {'nome': 'Backups', 'icone': 'fa-database', 'descricao': 'Backup manual do banco de dados e histórico de versões salvas.', 'disponivel': False, 'url': '#'},
        {'nome': 'Controle de Versões', 'icone': 'fa-box-archive', 'descricao': 'Histórico de versões do Professor IA e o que mudou em cada uma.', 'disponivel': False, 'url': '#'},
        {'nome': 'Feature Flags', 'icone': 'fa-flag', 'descricao': 'Libere funcionalidades novas de forma controlada, por perfil ou usuário.', 'disponivel': True, 'url': url_for('dev_feature_flags')},
        {'nome': 'Usuários e Permissões', 'icone': 'fa-users-gear', 'descricao': 'Gerencie contas de professores: ativar, bloquear, redefinir senha, papel.', 'disponivel': False, 'url': '#'},
        {'nome': 'Configurações Técnicas', 'icone': 'fa-gears', 'descricao': 'Parâmetros técnicos gerais da plataforma.', 'disponivel': False, 'url': '#'},
    ]
    return render_template(
        'central_dev.html', modulos=modulos,
        name=session.get('user_name', ''), school=session.get('user_school', '')
    )

def _parse_data_log(texto):
    """Converte 'dd/mm/AAAA HH:MM:SS' (formato usado em todo o sistema) para datetime.
    Retorna None se não conseguir — nunca derruba a página por causa de uma data mal formada."""
    if not texto:
        return None
    for fmt in ('%d/%m/%Y %H:%M:%S', '%d/%m/%Y %H:%M'):
        try:
            return datetime.strptime(texto, fmt)
        except ValueError:
            continue
    return None

@app.route('/desenvolvedor/dashboard-tecnico')
@requer_desenvolvedor
def dev_dashboard_tecnico():
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) FROM usuarios")
    total_usuarios = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM usuarios WHERE ativo = 1")
    usuarios_ativos = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(DISTINCT escola) FROM usuarios WHERE escola != ''")
    total_escolas = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM usuarios WHERE role = 'professor' AND ativo = 1")
    professores_ativos = cursor.fetchone()[0]

    # Materiais gerados por módulo (dados reais — nada fictício)
    cursor.execute("SELECT tipo_modulo, COUNT(*) as qtd FROM materiais GROUP BY tipo_modulo")
    contagem_modulo = {row['tipo_modulo']: row['qtd'] for row in cursor.fetchall()}
    cursor.execute("SELECT COUNT(*) FROM materiais")
    total_materiais_gerados = cursor.fetchone()[0]

    # Erros nas últimas 24h — o campo criado_em é texto (dd/mm/AAAA HH:MM:SS), então
    # filtramos em Python em vez de confiar em comparação de string no SQLite.
    cursor.execute("SELECT criado_em, nivel FROM system_errors")
    agora = datetime.now()
    erros_24h = 0
    for row in cursor.fetchall():
        dt = _parse_data_log(row['criado_em'])
        if dt and (agora - dt) <= timedelta(hours=24):
            erros_24h += 1

    # Uso dos últimos 7 dias, por módulo — para o gráfico
    cursor.execute("SELECT tipo_modulo, criado_em FROM materiais")
    todos_materiais = cursor.fetchall()
    conn.close()

    dias = [(agora - timedelta(days=i)).date() for i in range(6, -1, -1)]
    uso_por_dia = {d: 0 for d in dias}
    for row in todos_materiais:
        dt = _parse_data_log(row['criado_em'])
        if dt and dt.date() in uso_por_dia:
            uso_por_dia[dt.date()] += 1
    maximo_uso = max(uso_por_dia.values()) if uso_por_dia and max(uso_por_dia.values()) > 0 else 1
    grafico_uso = [
        {
            'label': d.strftime('%d/%m'),
            'valor': uso_por_dia[d],
            'altura_pct': round((uso_por_dia[d] / maximo_uso) * 100)
        }
        for d in dias
    ]

    # Status do banco de dados — checagem real, não suposição
    try:
        conn_teste = conectar(DATABASE_PATH)
        conn_teste.execute("SELECT 1")
        conn_teste.close()
        status_banco = True
    except Exception:
        status_banco = False

    return render_template(
        'dev_dashboard.html',
        name=session.get('user_name', ''),
        total_usuarios=total_usuarios, usuarios_ativos=usuarios_ativos,
        total_escolas=total_escolas, professores_ativos=professores_ativos,
        total_materiais_gerados=total_materiais_gerados,
        planejamentos=contagem_modulo.get('Plano de Aula', 0) + contagem_modulo.get('Planejamento Bimestral', 0),
        atividades=contagem_modulo.get('Banco de Atividades', 0),
        provas=contagem_modulo.get('Gerador de Provas', 0) + contagem_modulo.get('Simulados', 0),
        sequencias=contagem_modulo.get('Sequência Didática', 0),
        consultas_ia=contagem_modulo.get('Tira-Dúvidas com IA', 0),
        erros_24h=erros_24h,
        gemini_configurado=bool(GEMINI_API_KEY),
        mistral_configurado=bool(MISTRAL_API_KEY),
        status_banco=status_banco,
        grafico_uso=grafico_uso,
    )

@app.route('/desenvolvedor/logs')
@requer_desenvolvedor
def dev_logs():
    filtro_data = request.args.get('data', '').strip()
    filtro_usuario = request.args.get('usuario', '').strip()
    filtro_modulo = request.args.get('modulo', '').strip()
    filtro_status = request.args.get('status', '').strip()

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    condicoes = []
    parametros = []
    if filtro_usuario:
        condicoes.append("(usuario_email LIKE ? OR nome_usuario LIKE ?)")
        parametros.extend([f"%{filtro_usuario}%", f"%{filtro_usuario}%"])
    if filtro_modulo:
        condicoes.append("modulo = ?")
        parametros.append(filtro_modulo)
    if filtro_status:
        condicoes.append("status = ?")
        parametros.append(filtro_status)
    if filtro_data:
        try:
            data_fmt = datetime.strptime(filtro_data, '%Y-%m-%d').strftime('%d/%m/%Y')
            condicoes.append("substr(criado_em, 1, 10) = ?")
            parametros.append(data_fmt)
        except ValueError:
            pass

    where = f"WHERE {' AND '.join(condicoes)}" if condicoes else ""
    cursor.execute(f"SELECT * FROM system_logs {where} ORDER BY id DESC LIMIT 300", parametros)
    logs = cursor.fetchall()

    cursor.execute("SELECT DISTINCT modulo FROM system_logs WHERE modulo != '' ORDER BY modulo")
    modulos_disponiveis = [row['modulo'] for row in cursor.fetchall()]
    conn.close()

    return render_template(
        'dev_logs.html', logs=logs, modulos_disponiveis=modulos_disponiveis,
        filtro_data=filtro_data, filtro_usuario=filtro_usuario, filtro_modulo=filtro_modulo, filtro_status=filtro_status,
        name=session.get('user_name', '')
    )

@app.route('/desenvolvedor/erros')
@requer_desenvolvedor
def dev_erros():
    filtro_nivel = request.args.get('nivel', '').strip()
    filtro_status = request.args.get('status', '').strip()

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    condicoes = []
    parametros = []
    if filtro_nivel:
        condicoes.append("nivel = ?")
        parametros.append(filtro_nivel)
    if filtro_status:
        condicoes.append("status = ?")
        parametros.append(filtro_status)

    where = f"WHERE {' AND '.join(condicoes)}" if condicoes else ""
    cursor.execute(f"SELECT * FROM system_errors {where} ORDER BY id DESC LIMIT 300", parametros)
    erros = cursor.fetchall()
    conn.close()

    return render_template(
        'dev_erros.html', erros=erros, filtro_nivel=filtro_nivel, filtro_status=filtro_status,
        name=session.get('user_name', '')
    )

@app.route('/desenvolvedor/erros/<int:erro_id>/resolver', methods=['POST'])
@requer_desenvolvedor
def dev_resolver_erro(erro_id):
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE system_errors SET status = 'resolvido' WHERE id = ?", (erro_id,))
    conn.commit()
    conn.close()
    registrar_log(session.get('user_email', ''), session.get('user_name', ''), 'Central de Erros', f'Marcou erro #{erro_id} como resolvido')
    return redirect(url_for('dev_erros'))

@app.route('/desenvolvedor/central-ia')
@requer_desenvolvedor
def dev_central_ia():
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) FROM ai_requisicoes")
    total_requisicoes = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM ai_requisicoes WHERE sucesso = 1")
    requisicoes_sucesso = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM ai_requisicoes WHERE sucesso = 0")
    requisicoes_erro = cursor.fetchone()[0]
    cursor.execute("SELECT AVG(duracao_ms) FROM ai_requisicoes WHERE sucesso = 1")
    tempo_medio_row = cursor.fetchone()[0]
    tempo_medio_ms = round(tempo_medio_row) if tempo_medio_row else None
    cursor.execute("SELECT SUM(tokens_entrada), SUM(tokens_saida) FROM ai_requisicoes")
    soma_tokens = cursor.fetchone()
    tokens_entrada_total = soma_tokens[0]
    tokens_saida_total = soma_tokens[1]

    cursor.execute("SELECT provedor, COUNT(*) as qtd, SUM(sucesso) as sucessos FROM ai_requisicoes GROUP BY provedor ORDER BY qtd DESC")
    uso_por_provedor = cursor.fetchall()

    cursor.execute("SELECT * FROM ai_prompts ORDER BY nome_exibicao")
    prompts_migrados = {row['modulo_chave']: row for row in cursor.fetchall()}
    conn.close()

    # Garante que os 3 módulos migrados já tenham uma linha semeada, mesmo se
    # ainda ninguém salvou nada (primeira visita à tela).
    lista_prompts = []
    for chave, info in PROMPTS_PADRAO_FABRICA.items():
        if chave not in prompts_migrados:
            obter_prompt_ativo(chave)  # semeia
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM ai_prompts ORDER BY nome_exibicao")
    lista_prompts = cursor.fetchall()
    conn.close()

    modulos_nao_migrados = [
        cfg['nome'] for chave, cfg in MODULOS.items()
        if chave not in PROMPTS_PADRAO_FABRICA
    ]

    return render_template(
        'dev_central_ia.html',
        name=session.get('user_name', ''),
        total_requisicoes=total_requisicoes, requisicoes_sucesso=requisicoes_sucesso, requisicoes_erro=requisicoes_erro,
        tempo_medio_ms=tempo_medio_ms, tokens_entrada_total=tokens_entrada_total, tokens_saida_total=tokens_saida_total,
        uso_por_provedor=uso_por_provedor, prompts=lista_prompts, modulos_nao_migrados=modulos_nao_migrados,
        gemini_configurado=bool(GEMINI_API_KEY), mistral_configurado=bool(MISTRAL_API_KEY),
    )

@app.route('/desenvolvedor/central-ia/prompts/<modulo_chave>', methods=['GET', 'POST'])
@requer_desenvolvedor
def dev_editar_prompt(modulo_chave):
    if modulo_chave not in PROMPTS_PADRAO_FABRICA:
        abort(404)

    erro_validacao = None
    sucesso_salvar = request.args.get('sucesso') == '1'

    if request.method == 'POST':
        novo_template = request.form.get('template', '')
        valido, mensagem_erro = validar_prompt_template(novo_template, CONTEXTO_EXEMPLO_VALIDACAO)

        if not valido:
            erro_validacao = mensagem_erro
        else:
            conn = conectar(DATABASE_PATH)
            cursor = conn.cursor()
            cursor.execute("SELECT versao FROM ai_prompts WHERE modulo_chave = ?", (modulo_chave,))
            row = cursor.fetchone()
            versao_atual = row[0] if row else 0
            nova_versao = versao_atual + 1
            agora = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
            autor = session.get('user_name', 'Desenvolvedor')

            cursor.execute('''
                UPDATE ai_prompts SET template = ?, versao = ?, atualizado_em = ?, atualizado_por = ?
                WHERE modulo_chave = ?
            ''', (novo_template, nova_versao, agora, autor, modulo_chave))
            cursor.execute('''
                INSERT INTO ai_prompt_versions (modulo_chave, versao, template, criado_em, criado_por)
                VALUES (?, ?, ?, ?, ?)
            ''', (modulo_chave, nova_versao, novo_template, agora, autor))
            conn.commit()
            conn.close()

            registrar_log(session.get('user_email', ''), autor, 'Central de IA', f'Editou o prompt de {PROMPTS_PADRAO_FABRICA[modulo_chave]["nome_exibicao"]}', detalhes=f'Nova versão: v{nova_versao}')
            return redirect(url_for('dev_editar_prompt', modulo_chave=modulo_chave, sucesso=1))

    obter_prompt_ativo(modulo_chave)  # garante que existe (semeia se for a primeira vez)
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM ai_prompts WHERE modulo_chave = ?", (modulo_chave,))
    prompt_info = cursor.fetchone()

    carregar_versao = request.args.get('carregar_versao', type=int)
    versao_carregada = None
    if request.method == 'GET' and carregar_versao:
        cursor.execute("SELECT * FROM ai_prompt_versions WHERE modulo_chave = ? AND versao = ?", (modulo_chave, carregar_versao))
        versao_carregada = cursor.fetchone()
    conn.close()

    if request.method == 'POST':
        template_exibido = request.form.get('template', prompt_info['template'])
    elif versao_carregada:
        template_exibido = versao_carregada['template']
    else:
        template_exibido = prompt_info['template']

    return render_template(
        'dev_editar_prompt.html',
        name=session.get('user_name', ''),
        modulo_chave=modulo_chave, prompt_info=prompt_info, template_exibido=template_exibido,
        variaveis=PROMPTS_PADRAO_FABRICA[modulo_chave]['variaveis'],
        erro_validacao=erro_validacao, sucesso_salvar=sucesso_salvar,
        versao_carregada=carregar_versao if versao_carregada else None,
    )

@app.route('/desenvolvedor/central-ia/prompts/<modulo_chave>/historico')
@requer_desenvolvedor
def dev_historico_prompt(modulo_chave):
    if modulo_chave not in PROMPTS_PADRAO_FABRICA:
        abort(404)
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM ai_prompt_versions WHERE modulo_chave = ? ORDER BY versao DESC", (modulo_chave,))
    versoes = cursor.fetchall()
    conn.close()
    return render_template(
        'dev_historico_prompt.html', name=session.get('user_name', ''),
        modulo_chave=modulo_chave, nome_exibicao=PROMPTS_PADRAO_FABRICA[modulo_chave]['nome_exibicao'], versoes=versoes,
    )

@app.get('/healthz')
def healthz():
    return {
        'ok': True,
        'app': 'professor-ia',
        'commit': os.environ.get('RENDER_GIT_COMMIT'),
        'database': 'postgresql' if os.environ.get('DATABASE_URL') else 'sqlite',
    }


@app.route('/')
def index():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    return redirect(url_for('inicio'))

@app.route('/login', methods=['GET', 'POST'])
@app.route('/login/administrador', methods=['GET', 'POST'], endpoint='login_administrador',
           defaults={'administrador': True})
def login(administrador=False):
    erro = None
    sucesso = request.args.get('sucesso')
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('senha', '').strip()

        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT nome, escola, senha, role, ativo FROM usuarios WHERE LOWER(email) = ?", (email,))
        user = cursor.fetchone()

        conta_autorizada = not administrador or (
            email == os.environ.get('DEVELOPER_EMAIL', '').strip().lower()
            and user and user[3] == 'desenvolvedor'
        )
        if conta_autorizada and user and check_password_hash(user[2], password):
            if not user[4]:  # ativo == 0
                conn.close()
                registrar_log(email, user[0], 'Autenticação', 'Tentativa de login', 'Conta desativada', status='erro')
                erro = "Esta conta foi desativada. Entre em contato com o administrador."
                return render_template('login.html', erro=erro, sucesso=sucesso, administrador=administrador)

            session.clear()
            session.permanent = True
            session['logged_in'] = True
            session['user_email'] = email
            session['user_name'] = user[0]
            session['user_school'] = user[1]
            session['user_role'] = user[3] or 'professor'
            conn.close()
            registrar_log(email, user[0], 'Autenticação', 'Login', status='sucesso')
            return redirect(url_for('central_desenvolvimento' if administrador else 'inicio'))
        else:
            conn.close()
            registrar_log(email, '', 'Autenticação', 'Tentativa de login', 'Credenciais inválidas', status='erro')
            erro = "E-mail ou senha incorretos."
    return render_template('login.html', erro=erro, sucesso=sucesso, administrador=administrador)

@app.route('/cadastro', methods=['GET', 'POST'])
def cadastro():
    erro = None
    if request.method == 'POST':
        nome = request.form.get('nome', '').strip()
        escola = request.form.get('escola', '').strip()
        email = request.form.get('email', '').strip().lower()
        senha = request.form.get('senha', '').strip()
        
        if not nome or not escola or not email or not senha:
            erro = "Todos os campos são obrigatórios."
        elif len(senha) < 6:
            erro = 'Use uma senha com pelo menos 6 caracteres.'
        else:
            try:
                agora = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
                conn = conectar(DATABASE_PATH)
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO usuarios (nome, escola, email, senha, role, ativo, created_at, updated_at) VALUES (?, ?, ?, ?, 'professor', 1, ?, ?)",
                    (nome, escola, email, generate_password_hash(senha), agora, agora)
                )
                conn.commit()
                conn.close()
                return redirect(url_for('login', sucesso="Conta criada com sucesso! Faça login."))
            except IntegrityError:
                erro = "Este e-mail já está cadastrado no sistema."
    return render_template('cadastro.html', erro=erro)

@app.route('/inicio')
def inicio():
    if not session.get('logged_in'):
        return redirect(url_for('login'))

    email = session.get('user_email', '')
    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Total de materiais e favoritos (dados reais do banco, sem números fictícios)
    cursor.execute("SELECT COUNT(*) FROM materiais WHERE usuario_email = ?", (email,))
    total_materiais = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM materiais WHERE usuario_email = ? AND favorito = 1", (email,))
    total_favoritos = cursor.fetchone()[0]

    # Contagem por módulo (para os cards de atalho mostrarem quantos materiais existem em cada um)
    cursor.execute("SELECT tipo_modulo, COUNT(*) as qtd FROM materiais WHERE usuario_email = ? GROUP BY tipo_modulo", (email,))
    contagem_por_modulo = {row['tipo_modulo']: row['qtd'] for row in cursor.fetchall()}

    # 5 materiais mais recentes
    cursor.execute("SELECT * FROM materiais WHERE usuario_email = ? ORDER BY id DESC LIMIT 5", (email,))
    materiais_recentes = cursor.fetchall()

    # 5 favoritos mais recentes
    cursor.execute("SELECT * FROM materiais WHERE usuario_email = ? AND favorito = 1 ORDER BY id DESC LIMIT 5", (email,))
    favoritos_recentes = cursor.fetchall()

    # "Continuar de onde parei" — o material mais recente, se existir algum
    continuar = materiais_recentes[0] if materiais_recentes else None

    conn.close()

    # Módulos existentes hoje, na ordem do menu, com a contagem real de cada um
    atalhos_ativos = []
    for chave, cfg in MODULOS.items():
        if chave in ('duvidas', 'relatorios'):
            continue  # não geram "materiais" salvos da mesma forma; ficam só no menu lateral
        atalhos_ativos.append({
            'chave': chave, 'nome': cfg['nome'], 'icone': cfg['icone'],
            'qtd': contagem_por_modulo.get(cfg['nome'], 0)
        })

    # Módulos da v2.0 ainda não implementados — aparecem no dashboard como prévia,
    # desabilitados, para não gerar um link quebrado.
    atalhos_em_breve = [
        {'nome': 'Diagnóstico da Turma', 'icone': 'fa-chart-pie'},
        {'nome': 'Assistente Pedagógico', 'icone': 'fa-comments'},
    ]

    hora_atual = datetime.now().hour
    if hora_atual < 12:
        saudacao = "Bom dia"
    elif hora_atual < 18:
        saudacao = "Boa tarde"
    else:
        saudacao = "Boa noite"

    return render_template(
        'inicio.html',
        app_name="Professor IA", name=session.get('user_name', ''), school=session.get('user_school', ''),
        saudacao=saudacao,
        total_materiais=total_materiais, total_favoritos=total_favoritos,
        materiais_recentes=materiais_recentes, favoritos_recentes=favoritos_recentes,
        continuar=continuar,
        atalhos_ativos=atalhos_ativos, atalhos_em_breve=atalhos_em_breve,
    )

def tela_correcao(material=None, resultado=None, erro=None, status=200):
    protocolo = URLSafeTimedSerializer(app.secret_key, salt='revisao-avaliacao')
    token = protocolo.dumps({'email': session.get('user_email'), 'material': material[0] if material else None,
                             'resultado': resultado}) if resultado else None
    resposta = make_response(render_template(
        'corrigir_avaliacao.html', material=material, resultado=resultado, erro=erro, token=token,
    ), status)
    resposta.headers['Cache-Control'] = 'no-store'
    return resposta


@app.errorhandler(RequestEntityTooLarge)
def envio_grande(erro):
    if request.endpoint == 'corrigir_avaliacao':
        return tela_correcao(erro='Envie até 4 fotos de no máximo 2 MB cada.', status=413)
    return erro


@app.route('/corrigir-avaliacao', methods=['GET', 'POST'])
def corrigir_avaliacao():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    material = None
    referencia = 'Use os enunciados nas fotos para obter as respostas esperadas.'
    if 'material' in request.args:
        material_id = request.args.get('material', type=int)
        with closing(conectar(DATABASE_PATH)) as conn:
            material = conn.execute(
                'SELECT id, titulo, tipo_modulo, conteudo_html, info_pedagogica FROM materiais WHERE id = ? AND usuario_email = ?',
                (material_id, session.get('user_email')),
            ).fetchone()
        if not material or material[2] not in MODULOS_QUESTOES:
            abort(404)
        prova = BeautifulSoup(material[3] or '', 'html.parser').get_text(' ', strip=True)
        gabarito = BeautifulSoup(material[4] or '', 'html.parser').select_one('.gabarito-tela')
        respostas = gabarito.get_text(' ', strip=True) if gabarito else ''
        referencia = f'Prova original (dados de referência): {prova[:28000]}\nGabarito registrado: {respostas[:8000]}'
    if request.method == 'GET':
        return tela_correcao(material)
    resultado = revisao = None
    provas = []
    if 'revisao' in request.form:
        try:
            protocolo = URLSafeTimedSerializer(app.secret_key, salt='revisao-avaliacao')
            dados = protocolo.loads(request.form.get('token', ''), max_age=7200)
            if dados['email'] != session.get('user_email') or dados['material'] != (material[0] if material else None):
                abort(403)
        except BadData:
            return tela_correcao(material, erro='A revisão expirou. Envie as fotos de novo.', status=400)
        resultado = dados['resultado']
        numero = request.form.get('prova', type=int)
        anterior = [item for item in resultado if item['prova'] == numero]
        relato = request.form.get('revisao', '').strip()
        if not anterior or not 1 <= len(relato) <= 2000:
            return tela_correcao(material, resultado, erro='Selecione uma prova e descreva a inconsistência.', status=400)
        revisao = {'prova': numero, 'correcao_anterior': anterior, 'pedido_do_professor': relato}
    else:
        for indice in range(MAX_PAGINAS if material else 1):
            campo = 'fotos' if indice == 0 else f'fotos_{indice + 1}'
            grupo = [foto for foto in request.files.getlist(campo) if foto.filename]
            if grupo:
                provas.append(grupo)
        if not 1 <= sum(map(len, provas)) <= MAX_PAGINAS:
            return tela_correcao(material, erro='Envie de 1 a 4 fotos no total, separadas por prova.', status=400)
        if request.form.get('anonimizado') != '1':
            return tela_correcao(material, erro='Confirme que retirou os dados pessoais antes do envio.', status=400)
    chave = limpar_chave_gemini(GEMINI_API_KEY)
    if not chave:
        return tela_correcao(material, resultado, erro='O Gemini ainda não está configurado neste ambiente.', status=503)
    try:
        novos = corrigir(provas, referencia, chave, revisao)
        if revisao:
            atualizados = {item['questao']: item for item in novos}
            if set(atualizados) != {item['questao'] for item in anterior}:
                raise RuntimeError('A revisão não manteve todas as questões. Especifique a inconsistência e tente novamente.')
            resultado = [atualizados[item['questao']] if item['prova'] == numero else item for item in resultado]
        else:
            resultado = novos
    except ValueError as erro:
        return tela_correcao(material, resultado, erro=str(erro), status=400)
    except RuntimeError as erro:
        return tela_correcao(material, resultado, erro=str(erro), status=503)
    return tela_correcao(material, resultado)


@app.route('/dashboard', methods=['GET', 'POST'])
@app.route('/gerador', methods=['GET', 'POST'])
def dashboard():
    if not session.get('logged_in'):
        return redirect(url_for('login'))

    form_type = request.args.get('form_type') or request.form.get('form_type') or 'plano'
    if form_type not in MODULOS:
        form_type = 'plano'
        
    config_modulo = MODULOS[form_type]
    conteudo = ""

    # Gerenciador de Funcionalidades: bloqueio global (afeta todo mundo, inclusive Desenvolvedor)
    if not funcionalidade_esta_ativa(config_modulo['nome']):
        return render_template(
            'modulo_indisponivel.html', app_name="Professor IA",
            name=session.get('user_name', ''), school=session.get('user_school', ''),
            nome_modulo=config_modulo['nome'], motivo='desativado'
        )

    # Feature Flags: liberação granular por público-alvo (Desenvolvedor / Beta / Todos)
    chave_flag = {'sequencia': 'sequencia_didatica_beta'}.get(form_type)
    if chave_flag and not usuario_tem_acesso_flag(chave_flag):
        return render_template(
            'modulo_indisponivel.html', app_name="Professor IA",
            name=session.get('user_name', ''), school=session.get('user_school', ''),
            nome_modulo=config_modulo['nome'], motivo='beta'
        )
    
    tema = request.form.get('tema', '').strip()
    disciplina = request.form.get('disciplina', '').strip()
    ano = request.form.get('ano', '').strip()
    bncc = request.form.get('bncc', '').strip()
    tipo_prova = request.form.get('tipo_prova', '').strip()
    qtd_questoes = request.form.get('qtd_questoes', '5' if form_type == 'atividades' else '10').strip()
    nivel = request.form.get('nivel', '').strip()

    # Campos específicos do Planejamento Bimestral
    numero_plano = request.form.get('numero_plano', '').strip()
    bimestre = request.form.get('bimestre', '1º BIM').strip()
    data_inicio = request.form.get('data_inicio', '').strip()
    data_fim = request.form.get('data_fim', '').strip()
    turma = request.form.get('turma', '').strip()
    turno = request.form.get('turno', '').strip()
    modalidade = request.form.get('modalidade', 'Presencial').strip()
    ano_letivo = request.form.get('ano_letivo', '').strip()
    inep = request.form.get('inep', '').strip()
    endereco_escola = request.form.get('endereco_escola', '').strip()
    cidade_escola = request.form.get('cidade_escola', '').strip()
    estado_escola = request.form.get('estado_escola', 'MA').strip()
    zona_escola = request.form.get('zona_escola', '').strip()
    telefone_escola = request.form.get('telefone_escola', '').strip()
    email_escola = request.form.get('email_escola', '').strip()
    observacoes = request.form.get('observacoes', '').strip()

    # Campos específicos do Banco de Atividades e Projetos
    tipos_atividade = request.form.getlist('tipos_atividade')
    tipos_projeto = request.form.getlist('tipos_projeto')
    duracao = request.form.get('duracao', '').strip()
    objetivo = request.form.get('objetivo', '').strip()

    # Campos específicos do módulo de Alfabetização e Reforço de Leitura
    nivel_leitura = request.form.get('nivel_leitura', '').strip()
    dificuldades_observadas = request.form.get('dificuldades_observadas', '').strip()
    focos_alfabetizacao = request.form.getlist('focos_alfabetizacao')
    duracao_alfabetizacao = request.form.get('duracao_alfabetizacao', '').strip()

    # Campos específicos do módulo de Simulados
    tipo_simulado = request.form.get('tipo_simulado', 'Simulado Geral / Diagnóstico').strip()
    duracao_simulado = request.form.get('duracao_simulado', '').strip()
    qtd_questoes_simulado = request.form.get('qtd_questoes_simulado', '20').strip()

    # Campos específicos da Sequência Didática
    quantidade_aulas = request.form.get('quantidade_aulas', '5').strip()
    objetivos_especificos = request.form.get('objetivos_especificos', '').strip()
    perfil_turma = request.form.get('perfil_turma', '').strip()
    dificuldades_turma = request.form.get('dificuldades_turma', '').strip()
    recursos_disponiveis = request.form.get('recursos_disponiveis', '').strip()
    metodologia_preferida = request.form.get('metodologia_preferida', '').strip()

    material_id = None
    mensagem_geracao = None
    info_pedagogica = ""
    logo_escola = ''
    layout_colunas = 1 if request.form.get('layout_colunas') == '1' else 2
    if request.method == 'POST' and request.form.get('incluir_logo') == '1':
        arquivo = request.files.get('logo_escola')
        try:
            if not arquivo or not arquivo.filename:
                raise ValueError('Selecione um arquivo para incluir o brasão da escola.')
            logo_escola = ler_logo_escola(arquivo)
        except ValueError as erro:
            mensagem_geracao = str(erro)

    pode_gerar = tema or (form_type == 'alfabetizacao' and (nivel_leitura or dificuldades_observadas))
    if request.method == 'POST' and form_type in ('avaliacoes', 'atividades', 'simulados'):
        quantidade = qtd_questoes_simulado if form_type == 'simulados' else qtd_questoes
        if not re.fullmatch(r'[0-9]{1,2}', quantidade) or not 1 <= int(quantidade) <= MAX_QUESTOES:
            mensagem_geracao = f'Informe uma quantidade inteira entre 1 e {MAX_QUESTOES} questões.'
        elif form_type == 'atividades' and len(tipos_atividade) > int(quantidade):
            mensagem_geracao = 'Escolha pelo menos uma questão para cada tipo de atividade selecionado.'
    if request.method == 'POST' and pode_gerar and not mensagem_geracao:
        conteudo, info_pedagogica, geracao_sucesso = executar_geracao_ia(
            tipo_modulo=config_modulo['nome'],
            disciplina=disciplina,
            ano=ano,
            tema=tema,
            bncc=bncc,
            tipo_prova=tipo_prova,
            qtd_questoes=qtd_questoes,
            nivel=nivel,
            nome_professor=session.get('user_name', 'Professor(a)'),
            nome_escola=session.get('user_school', 'Instituição de Ensino'),
            usuario_email=session.get('user_email', ''),
            numero_plano=numero_plano,
            bimestre=bimestre,
            data_inicio=data_inicio,
            data_fim=data_fim,
            turma=turma,
            turno=turno,
            modalidade=modalidade,
            ano_letivo=ano_letivo,
            inep=inep,
            endereco_escola=endereco_escola,
            cidade_escola=cidade_escola,
            estado_escola=estado_escola,
            zona_escola=zona_escola,
            telefone_escola=telefone_escola,
            email_escola=email_escola,
            observacoes=observacoes,
            tipos_atividade=tipos_atividade,
            tipos_projeto=tipos_projeto,
            duracao=duracao,
            objetivo=objetivo,
            nivel_leitura=nivel_leitura,
            dificuldades_observadas=dificuldades_observadas,
            focos_alfabetizacao=focos_alfabetizacao,
            duracao_alfabetizacao=duracao_alfabetizacao,
            tipo_simulado=tipo_simulado,
            duracao_simulado=duracao_simulado,
            qtd_questoes_simulado=qtd_questoes_simulado,
            quantidade_aulas=quantidade_aulas,
            objetivos_especificos=objetivos_especificos,
            perfil_turma=perfil_turma,
            dificuldades_turma=dificuldades_turma,
            recursos_disponiveis=recursos_disponiveis,
            metodologia_preferida=metodologia_preferida
        )

        registrar_log(
            session.get('user_email', ''), session.get('user_name', ''),
            config_modulo['nome'], f"Gerou {config_modulo['nome'].lower()}",
            detalhes=f"Tema: {tema[:120]}" if tema else '',
            status='sucesso' if geracao_sucesso else 'erro'
        )

        if not geracao_sucesso:
            mensagem_geracao, conteudo = conteudo, ''
        else:
            try:
                with closing(conectar(DATABASE_PATH)) as conn, conn:
                    cursor = conn.execute(
                        """INSERT INTO materiais
                           (usuario_email, tipo_modulo, titulo, disciplina, ano, conteudo_html, favorito, criado_em, info_pedagogica, logo_escola, layout_colunas)
                           VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?) RETURNING id""",
                        (
                            session.get('user_email', ''), config_modulo['nome'], tema or config_modulo['nome'],
                            disciplina, ano, conteudo, datetime.now().strftime('%d/%m/%Y %H:%M'), info_pedagogica, logo_escola, layout_colunas
                        ),
                    )
                    material_id = cursor.fetchone()[0]
            except DatabaseError:
                material_id = None
                mensagem_geracao = 'O material foi gerado, mas não pôde ser salvo na biblioteca.'
                app.logger.exception('Falha ao salvar material na biblioteca')

    return render_template(
        'dashboard.html',
        form_type=form_type,
        config=config_modulo,
        conteudo=estilizar_questoes(conteudo, com_respostas=config_modulo['nome'] in MODULOS_QUESTOES),
        cabecalho=dados_cabecalho(tema, session.get('user_school'), session.get('user_name'),
                                  config_modulo['nome'], disciplina, ano, logo_escola),
        layout_colunas=layout_colunas,
        tem_gabarito=bool(BeautifulSoup(info_pedagogica or '', 'html.parser').select_one('.gabarito-tela')),
        mensagem_geracao=mensagem_geracao,
        material_id=material_id,
        info_pedagogica=info_pedagogica,
        tema=tema,
        disciplina=disciplina if disciplina else "Componente Curricular",
        ano=ano,
        bncc=bncc,
        tipo_prova=tipo_prova,
        qtd_questoes=qtd_questoes,
        nivel=nivel,
        numero_plano=numero_plano,
        bimestre=bimestre,
        data_inicio=data_inicio,
        data_fim=data_fim,
        turma=turma,
        turno=turno,
        modalidade=modalidade,
        ano_letivo=ano_letivo,
        inep=inep,
        endereco_escola=endereco_escola,
        cidade_escola=cidade_escola,
        estado_escola=estado_escola,
        zona_escola=zona_escola,
        telefone_escola=telefone_escola,
        email_escola=email_escola,
        observacoes=observacoes,
        tipos_atividade=tipos_atividade,
        tipos_projeto=tipos_projeto,
        duracao=duracao,
        objetivo=objetivo,
        nivel_leitura=nivel_leitura,
        dificuldades_observadas=dificuldades_observadas,
        focos_alfabetizacao=focos_alfabetizacao,
        duracao_alfabetizacao=duracao_alfabetizacao,
        tipo_simulado=tipo_simulado,
        duracao_simulado=duracao_simulado,
        qtd_questoes_simulado=qtd_questoes_simulado,
        TIPOS_ATIVIDADE=TIPOS_ATIVIDADE,
        TIPOS_PROJETO=TIPOS_PROJETO,
        NIVEIS_LEITURA=NIVEIS_LEITURA,
        FOCOS_ALFABETIZACAO=FOCOS_ALFABETIZACAO,
        TIPOS_SIMULADO=TIPOS_SIMULADO,
        app_name="Professor IA",
        name=session.get('user_name', 'Samuel Araújo Sousa'),     
        school=session.get('user_school', 'U.E. Prof. João Martins Neto')  
    )

@app.route('/exportar/<int:material_id>/<formato>')
def exportar_material(material_id, formato):
    if not session.get('logged_in'):
        return redirect(url_for('login'))

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM materiais WHERE id = ? AND usuario_email = ?", (material_id, session.get('user_email', '')))
    material = cursor.fetchone()
    conn.close()

    if not material:
        return redirect(url_for('dashboard'))

    titulo = material['titulo'] or material['tipo_modulo']
    escola = session.get('user_school', '')
    professor = session.get('user_name', '')
    nome_arquivo_base = re.sub(r'[^a-zA-Z0-9]+', '_', titulo)[:60] or 'documento'

    if formato == 'docx':
        buffer = gerar_docx(titulo, escola, professor, sanitizar_html_seguro(material['conteudo_html']), material['tipo_modulo'], material['disciplina'], material['ano'], material['logo_escola'], material['layout_colunas'] or 2)
        return send_file(
            buffer, as_attachment=True, download_name=f"{nome_arquivo_base}.docx",
            mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        )
    elif formato == 'gabarito':
        gabarito = BeautifulSoup(sanitizar_html_seguro(material['info_pedagogica']) or '', 'html.parser').select_one('.gabarito-tela')
        if not gabarito or not gabarito.get_text(strip=True):
            abort(404)
        cabecalho = dados_cabecalho(titulo, escola, professor, 'Gabarito', material['disciplina'],
                                    material['ano'], material['logo_escola'])
        return send_file(_render_documento_pdf(cabecalho, str(gabarito)), mimetype='application/pdf',
                         download_name=f'{nome_arquivo_base}_gabarito.pdf')
    elif formato == 'pdf':
        buffer = gerar_pdf(titulo, escola, professor, sanitizar_html_seguro(material['conteudo_html']), material['tipo_modulo'], material['disciplina'], material['ano'], material['logo_escola'], material['layout_colunas'] or 2)
        return send_file(buffer, as_attachment=True, download_name=f"{nome_arquivo_base}.pdf", mimetype='application/pdf')
    else:
        return redirect(url_for('dashboard'))

@app.route('/biblioteca')
def biblioteca():
    if not session.get('logged_in'):
        return redirect(url_for('login'))

    if not funcionalidade_esta_ativa('Biblioteca'):
        return render_template(
            'modulo_indisponivel.html', app_name="Professor IA",
            name=session.get('user_name', ''), school=session.get('user_school', ''),
            nome_modulo='Biblioteca', motivo='desativado'
        )

    email = session.get('user_email', '')
    apenas_favoritos = request.args.get('favoritos') == '1'
    busca = request.args.get('busca', '').strip()
    filtro_disciplina = request.args.get('disciplina', '').strip()
    filtro_ano = request.args.get('ano', '').strip()
    filtro_tipo = request.args.get('tipo', '').strip()
    filtro_data_inicio = request.args.get('data_inicio', '').strip()
    filtro_data_fim = request.args.get('data_fim', '').strip()
    filtro_pasta = request.args.get('pasta', '').strip()  # '' = todas, 'sem_pasta' = sem pasta, ou id da pasta

    condicoes = ["usuario_email = ?"]
    parametros = [email]

    if apenas_favoritos:
        condicoes.append("favorito = 1")
    if busca:
        # Pesquisa por título, tema/conteúdo (guardado no título) ou disciplina, num único campo
        condicoes.append("(titulo LIKE ? OR disciplina LIKE ?)")
        termo = f"%{busca}%"
        parametros.extend([termo, termo])
    if filtro_disciplina:
        condicoes.append("disciplina LIKE ?")
        parametros.append(f"%{filtro_disciplina}%")
    if filtro_ano:
        condicoes.append("ano LIKE ?")
        parametros.append(f"%{filtro_ano}%")
    if filtro_tipo:
        condicoes.append("tipo_modulo = ?")
        parametros.append(filtro_tipo)
    if filtro_data_inicio:
        # criado_em é salvo como texto 'dd/mm/AAAA HH:MM:SS' — comparação segura via data ISO auxiliar não existe,
        # então filtramos pelo prefixo de data já formatado enviado pelo formulário (AAAA-MM-DD -> convertido abaixo).
        try:
            data_ini_fmt = datetime.strptime(filtro_data_inicio, '%Y-%m-%d').strftime('%d/%m/%Y')
            condicoes.append("substr(criado_em, 1, 10) >= ?")
            parametros.append(data_ini_fmt)
        except ValueError:
            pass
    if filtro_data_fim:
        try:
            data_fim_fmt = datetime.strptime(filtro_data_fim, '%Y-%m-%d').strftime('%d/%m/%Y')
            condicoes.append("substr(criado_em, 1, 10) <= ?")
            parametros.append(data_fim_fmt)
        except ValueError:
            pass
    if filtro_pasta == 'sem_pasta':
        condicoes.append("pasta_id IS NULL")
    elif filtro_pasta.isdigit():
        condicoes.append("pasta_id = ?")
        parametros.append(int(filtro_pasta))

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    query = f"SELECT * FROM materiais WHERE {' AND '.join(condicoes)} ORDER BY id DESC"
    cursor.execute(query, parametros)
    materiais = cursor.fetchall()

    cursor.execute("SELECT * FROM pastas WHERE usuario_email = ? ORDER BY LOWER(nome)", (email,))
    pastas = cursor.fetchall()

    # Lista de disciplinas e tipos já usados pelo professor, para preencher os filtros com opções reais
    cursor.execute("SELECT DISTINCT disciplina FROM materiais WHERE usuario_email = ? AND disciplina != '' ORDER BY disciplina", (email,))
    disciplinas_disponiveis = [row['disciplina'] for row in cursor.fetchall()]
    cursor.execute("SELECT DISTINCT tipo_modulo FROM materiais WHERE usuario_email = ? AND tipo_modulo != '' ORDER BY tipo_modulo", (email,))
    tipos_disponiveis = [row['tipo_modulo'] for row in cursor.fetchall()]

    conn.close()

    return render_template(
        'biblioteca.html', materiais=materiais, apenas_favoritos=apenas_favoritos,
        busca=busca, filtro_disciplina=filtro_disciplina, filtro_ano=filtro_ano,
        filtro_tipo=filtro_tipo, filtro_data_inicio=filtro_data_inicio, filtro_data_fim=filtro_data_fim,
        filtro_pasta=filtro_pasta, pastas=pastas,
        disciplinas_disponiveis=disciplinas_disponiveis, tipos_disponiveis=tipos_disponiveis,
        app_name="Professor IA", name=session.get('user_name', ''), school=session.get('user_school', '')
    )

@app.route('/biblioteca/pastas/criar', methods=['POST'])
def criar_pasta():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    nome = request.form.get('nome', '').strip()
    if nome:
        conn = conectar(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO pastas (usuario_email, nome, criado_em) VALUES (?, ?, ?)",
            (session.get('user_email', ''), nome, datetime.now().strftime('%d/%m/%Y %H:%M:%S'))
        )
        conn.commit()
        conn.close()
    return redirect(url_for('biblioteca'))

@app.route('/biblioteca/pastas/excluir/<int:pasta_id>', methods=['POST'])
def excluir_pasta(pasta_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    email = session.get('user_email', '')
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    # Os materiais dentro da pasta NÃO são excluídos — só voltam a ficar "sem pasta".
    cursor.execute("UPDATE materiais SET pasta_id = NULL WHERE pasta_id = ? AND usuario_email = ?", (pasta_id, email))
    cursor.execute("DELETE FROM pastas WHERE id = ? AND usuario_email = ?", (pasta_id, email))
    conn.commit()
    conn.close()
    return redirect(url_for('biblioteca'))

@app.route('/biblioteca/material/<int:material_id>/mover', methods=['POST'])
def mover_material(material_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    email = session.get('user_email', '')
    pasta_id = request.form.get('pasta_id', '').strip()

    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    if pasta_id and pasta_id.isdigit():
        # Confere que a pasta pertence mesmo a este professor antes de mover
        cursor.execute("SELECT id FROM pastas WHERE id = ? AND usuario_email = ?", (int(pasta_id), email))
        if cursor.fetchone():
            cursor.execute("UPDATE materiais SET pasta_id = ? WHERE id = ? AND usuario_email = ?", (int(pasta_id), material_id, email))
    else:
        cursor.execute("UPDATE materiais SET pasta_id = NULL WHERE id = ? AND usuario_email = ?", (material_id, email))
    conn.commit()
    conn.close()
    return redirect(request.referrer or url_for('biblioteca'))

@app.route('/biblioteca/duplicar/<int:material_id>', methods=['POST'])
def duplicar_material(material_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    email = session.get('user_email', '')

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM materiais WHERE id = ? AND usuario_email = ?", (material_id, email))
    original = cursor.fetchone()

    if original:
        cursor.execute('''
            INSERT INTO materiais (usuario_email, tipo_modulo, titulo, disciplina, ano, conteudo_html, info_pedagogica, favorito, criado_em, pasta_id, logo_escola, layout_colunas)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?) RETURNING id
        ''', (
            email, original['tipo_modulo'], f"{original['titulo']} (Cópia)",
            original['disciplina'], original['ano'], original['conteudo_html'],
            original['info_pedagogica'], datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
            original['pasta_id'], original['logo_escola'], original['layout_colunas']
        ))
        novo_id = cursor.fetchone()[0]
        conn.commit()
        conn.close()
        return redirect(url_for('ver_material', material_id=novo_id))

    conn.close()
    return redirect(url_for('biblioteca'))

@app.route('/biblioteca/ver/<int:material_id>')
def ver_material(material_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM materiais WHERE id = ? AND usuario_email = ?", (material_id, session.get('user_email', '')))
    material = cursor.fetchone()
    conn.close()

    if not material:
        return redirect(url_for('biblioteca'))

    material = dict(material)
    for campo in ('conteudo_html', 'info_pedagogica'):
        material[campo] = sanitizar_html_seguro(material[campo])
    material['conteudo_html'] = estilizar_questoes(
        material['conteudo_html'], com_respostas=material['tipo_modulo'] in MODULOS_QUESTOES
    )
    return render_template(
        'material.html', material=material,
        cabecalho=dados_cabecalho(material['titulo'], session.get('user_school'), session.get('user_name'),
                                  material['tipo_modulo'], material['disciplina'], material['ano'], material['logo_escola']),
        tem_gabarito=bool(BeautifulSoup(material['info_pedagogica'] or '', 'html.parser').select_one('.gabarito-tela')),
        app_name="Professor IA", name=session.get('user_name', ''), school=session.get('user_school', '')
    )

@app.route('/biblioteca/favoritar/<int:material_id>', methods=['POST'])
def favoritar_material(material_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT favorito FROM materiais WHERE id = ? AND usuario_email = ?", (material_id, session.get('user_email', '')))
    row = cursor.fetchone()
    if row:
        novo_valor = 0 if row[0] == 1 else 1
        cursor.execute("UPDATE materiais SET favorito = ? WHERE id = ?", (novo_valor, material_id))
        conn.commit()
    conn.close()
    return redirect(request.referrer or url_for('biblioteca'))

@app.route('/biblioteca/editar/<int:material_id>', methods=['POST'])
def editar_material(material_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    novo_titulo = request.form.get('title', '').strip()
    novo_conteudo = sanitizar_html_seguro(request.form.get('content', '').strip())
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE materiais SET titulo = ?, conteudo_html = ? WHERE id = ? AND usuario_email = ?",
        (novo_titulo, novo_conteudo, material_id, session.get('user_email', ''))
    )
    alterado = cursor.rowcount
    conn.commit()
    conn.close()

    if not alterado:
        abort(404)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return {'status': 'ok', 'material_id': material_id}

    return redirect(url_for('ver_material', material_id=material_id))

@app.route('/biblioteca/excluir/<int:material_id>', methods=['POST'])
def excluir_material(material_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM materiais WHERE id = ? AND usuario_email = ?", (material_id, session.get('user_email', '')))
    conn.commit()
    conn.close()
    return redirect(url_for('biblioteca'))

@app.route('/banco-questoes')
def banco_questoes():
    if not session.get('logged_in'):
        return redirect(url_for('login'))

    if not funcionalidade_esta_ativa('Banco de Questões'):
        return render_template(
            'modulo_indisponivel.html', app_name="Professor IA",
            name=session.get('user_name', ''), school=session.get('user_school', ''),
            nome_modulo='Banco de Questões', motivo='desativado'
        )

    filtro_ano = request.args.get('ano', '').strip()
    filtro_disciplina = request.args.get('disciplina', '').strip()
    filtro_conteudo = request.args.get('conteudo', '').strip()
    filtro_bncc = request.args.get('bncc', '').strip()
    filtro_dificuldade = request.args.get('dificuldade', '').strip()

    query = "SELECT * FROM banco_questoes WHERE usuario_email = ?"
    params = [session.get('user_email', '')]
    if filtro_ano:
        query += " AND ano LIKE ?"; params.append(f"%{filtro_ano}%")
    if filtro_disciplina:
        query += " AND disciplina LIKE ?"; params.append(f"%{filtro_disciplina}%")
    if filtro_conteudo:
        query += " AND conteudo LIKE ?"; params.append(f"%{filtro_conteudo}%")
    if filtro_bncc:
        query += " AND bncc LIKE ?"; params.append(f"%{filtro_bncc}%")
    if filtro_dificuldade:
        query += " AND dificuldade = ?"; params.append(filtro_dificuldade)
    query += " ORDER BY id DESC"

    conn = conectar(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(query, params)
    questoes = [dict(questao) for questao in cursor.fetchall()]
    for questao in questoes:
        questao['enunciado_html'] = sanitizar_html_seguro(questao['enunciado_html'])
    conn.close()

    return render_template(
        'banco_questoes.html', questoes=questoes,
        filtro_ano=filtro_ano, filtro_disciplina=filtro_disciplina, filtro_conteudo=filtro_conteudo,
        filtro_bncc=filtro_bncc, filtro_dificuldade=filtro_dificuldade,
        app_name="Professor IA", name=session.get('user_name', ''), school=session.get('user_school', '')
    )

@app.route('/banco-questoes/salvar', methods=['POST'])
def salvar_banco_questoes():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO banco_questoes (usuario_email, ano, disciplina, conteudo, bncc, dificuldade, enunciado_html, criado_em)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        session.get('user_email', ''),
        request.form.get('ano', ''),
        request.form.get('disciplina', ''),
        request.form.get('tema', ''),
        request.form.get('bncc', ''),
        request.form.get('nivel', ''),
        sanitizar_html_seguro(request.form.get('conteudo_html', '')),
        datetime.now().strftime('%d/%m/%Y %H:%M')
    ))
    conn.commit()
    conn.close()
    return redirect(request.referrer or url_for('banco_questoes'))

@app.route('/banco-questoes/excluir/<int:questao_id>', methods=['POST'])
def excluir_questao(questao_id):
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    conn = conectar(DATABASE_PATH)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM banco_questoes WHERE id = ? AND usuario_email = ?", (questao_id, session.get('user_email', '')))
    conn.commit()
    conn.close()
    return redirect(url_for('banco_questoes'))

@app.post('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=False)
