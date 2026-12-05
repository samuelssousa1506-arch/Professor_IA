# Configuração e publicação

## Variáveis de ambiente

Configure no ambiente de hospedagem:

- `FLASK_SECRET_KEY`: valor aleatório forte usado para assinar sessões. A aplicação não inicia sem essa variável.
- `GEMINI_API_KEY`: chave da API do Gemini, necessária para gerar materiais.
- `MISTRAL_API_KEY`: opcional; usada como provedor alternativo.
- `DEVELOPER_EMAIL` e `DEVELOPER_PASSWORD`: configure as duas juntas para criar ou provisionar a conta desenvolvedora. A senha deve ter pelo menos 12 caracteres. Ela é aplicada à conta em cada inicialização.
- `DEVELOPER_NAME` e `DEVELOPER_SCHOOL`: opcionais; personalizam os dados da conta desenvolvedora.

Gere uma chave de sessão com:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Nunca use a chave gerada como senha da conta e nunca a envie ao Git.

## Banco de dados

Configure `DATABASE_URL` no ambiente privado do Render com a conexão PostgreSQL do Neon. Sem essa variável, o app usa SQLite em `DATABASE_PATH` ou, por padrão, em `database.db`.

Para preservar dados anteriores, obtenha uma cópia íntegra do SQLite de produção antes de publicar. Com `DATABASE_URL` apontando para um banco PostgreSQL vazio, execute `python importar_sqlite.py caminho-do-backup.db`. A importação é transacional e recusa um destino que já contém tabelas, para evitar sobrescrever dados. Confira os totais antes de ativar a conexão no Render e teste login e biblioteca após o deploy.

Os arquivos SQLite que já foram commitados continuam no histórico do Git mesmo depois de adicionados ao `.gitignore`. Se contiverem dados reais, remova-os do repositório e do histórico com um procedimento de migração planejado, preserve os dados necessários em armazenamento seguro e troque senhas ou credenciais que possam ter sido expostas.
