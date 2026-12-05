"""Identidade visual e tratamento de brasões dos documentos pedagógicos."""
import base64
import re
from io import BytesIO

from bs4 import BeautifulSoup
from PIL import Image, ImageOps, UnidentifiedImageError

MODULOS_QUESTOES = {'Gerador de Provas', 'Simulados', 'Banco de Atividades'}
LIMITE_LOGO = 2 * 1024 * 1024


def nome_instituicao(escola):
    escola = (escola or '').strip()
    return escola if escola and escola.casefold() != 'professor ia' else 'Instituição de ensino'


def ler_logo_escola(arquivo):
    dados = arquivo.stream.read(LIMITE_LOGO + 1)
    if len(dados) > LIMITE_LOGO:
        raise ValueError('O brasão deve ter no máximo 2 MB.')
    try:
        with Image.open(BytesIO(dados), formats=('PNG', 'JPEG', 'WEBP')) as imagem:
            if imagem.width * imagem.height > 12_000_000 or getattr(imagem, 'is_animated', False):
                raise ValueError('Use uma imagem estática de até 12 megapixels.')
            imagem = ImageOps.exif_transpose(imagem).convert('RGBA')
            imagem.thumbnail((256, 256), Image.Resampling.LANCZOS)
            formato = Image.new('RGBA', (256, 256))
            formato.alpha_composite(imagem, ((256 - imagem.width) // 2, (256 - imagem.height) // 2))
            saida = BytesIO()
            formato.save(saida, format='PNG', optimize=True)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as erro:
        raise ValueError('Envie um brasão válido em PNG, JPEG ou WebP.') from erro
    return base64.b64encode(saida.getvalue()).decode('ascii')


def dados_cabecalho(titulo, escola, professor, modulo='', disciplina='', ano='', logo=''):
    titulos = {'Gerador de Provas': 'Avaliação', 'Simulados': 'Simulado', 'Banco de Atividades': 'Atividade'}
    rotulo = titulos.get(modulo)
    principal = f'{rotulo} de {disciplina}' if rotulo and disciplina else rotulo or modulo or 'Documento pedagógico'
    subtitulo = ' • '.join(dict.fromkeys(v for v in (titulo, ano) if v and v != principal))
    return dict(
        escola=nome_instituicao(escola), professor=professor or '',
        titulo=principal, subtitulo=subtitulo, disciplina=disciplina or '', ano=ano or '',
        avaliacao=modulo in MODULOS_QUESTOES,
        nota={'Gerador de Provas': 'Nota', 'Simulados': 'Pontuação'}.get(modulo),
        logo=logo or '',
    )


def estilizar_questoes(html):
    soup = BeautifulSoup(html or '', 'html.parser')
    for item in soup.select('.questao-item'):
        enunciado = item.find(['strong', 'b'])
        if enunciado:
            texto = enunciado.find(string=True, recursive=False)
            numero = re.match(r'^\s*(\d{1,3})[.)]\s*', texto or '')
            if numero and not enunciado.select_one('.documento-numero'):
                selo = soup.new_tag('span', attrs={'class': 'documento-numero'})
                selo.string = numero[1].zfill(2)
                texto.replace_with(selo, ' ' + texto[numero.end():])
        for texto in list(item.find_all(string=True)):
            if texto.parent.name in ('strong', 'b') or texto.parent.get('class') == ['documento-alternativa']:
                continue
            alternativa = re.match(r'^\s*([A-E])[.)]\s+', texto, re.I)
            if alternativa:
                selo = soup.new_tag('span', attrs={'class': 'documento-alternativa'})
                selo.string = alternativa[1].upper()
                texto.replace_with(selo, ' ' + texto[alternativa.end():])
    return str(soup)
