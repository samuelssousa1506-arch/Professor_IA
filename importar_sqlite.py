"""Import a verified Professor IA SQLite backup into an empty Postgres database."""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg import sql

from persistence import CursorPostgres


def importar(origem, destino, modelo):
    with closing(sqlite3.connect(origem.as_uri() + '?mode=ro', uri=True)) as fonte:
        fonte.execute('BEGIN')
        if fonte.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('O SQLite de origem não passou na verificação de integridade.')
        tabelas_fonte = {linha[0] for linha in fonte.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        if 'usuarios' not in tabelas_fonte:
            raise ValueError('O arquivo não contém a tabela de usuários do Professor IA.')

        with closing(sqlite3.connect(modelo)) as template:
            tabelas = template.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name != 'sqlite_sequence'"
            ).fetchall()
            esquema = [
                (nome, ddl, {linha[1] for linha in template.execute(f'PRAGMA table_info("{nome}")')})
                for nome, ddl in tabelas
            ]

        totais = {}
        with psycopg.connect(destino, connect_timeout=10, cursor_factory=CursorPostgres) as pg:
            pg.execute('SELECT pg_advisory_xact_lock(593034811)')
            if pg.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema()"
            ).fetchone():
                raise ValueError('O banco PostgreSQL de destino deve estar vazio.')

            for tabela, definicao, colunas_destino in esquema:
                pg.execute(definicao)
                if tabela not in tabelas_fonte:
                    continue
                leitura = fonte.execute(f'SELECT * FROM "{tabela}"')
                selecionadas = [(i, c[0]) for i, c in enumerate(leitura.description) if c[0] in colunas_destino]
                if not selecionadas:
                    continue
                consulta = sql.SQL('INSERT INTO {} ({}) VALUES ({})').format(
                    sql.Identifier(tabela),
                    sql.SQL(', ').join(sql.Identifier(c) for _, c in selecionadas),
                    sql.SQL(', ').join(sql.Placeholder() for _ in selecionadas),
                )
                total = 0
                with pg.cursor() as cursor:
                    while lote := leitura.fetchmany(250):
                        cursor.executemany(consulta, [tuple(linha[i] for i, _ in selecionadas) for linha in lote])
                        total += len(lote)
                if total:
                    pg.execute(
                        sql.SQL("SELECT setval(pg_get_serial_sequence(%s, 'id'), COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM {}").format(sql.Identifier(tabela)),
                        (tabela,),
                        prepare=False,
                    )
                totais[tabela] = total
        return totais


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sqlite', type=Path)
    args = parser.parse_args()
    origem = args.sqlite.resolve(strict=True)
    destino = os.environ.get('DATABASE_URL')
    if not destino:
        parser.error('Configure DATABASE_URL por meio de uma variável de ambiente protegida.')
    os.environ.update(DATABASE_URL='', DEVELOPER_EMAIL='', DEVELOPER_PASSWORD='')
    os.environ['FLASK_SECRET_KEY'] = 'modelo-de-esquema-local'
    with TemporaryDirectory() as pasta:
        modelo = Path(pasta) / 'modelo.db'
        os.environ['DATABASE_PATH'] = str(modelo)
        import app  # Inicializa o esquema em um SQLite temporário, sem dados de produção.
        totais = importar(origem, destino, modelo)
    for tabela, total in totais.items():
        print(f'{tabela}: {total} registro(s)')


if __name__ == '__main__':
    main()
