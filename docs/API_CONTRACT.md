# REST API Contract (`/api/v1`) — CLIPAÍ

## 1. Convenções Gerais

- **Base URL:** `/api/v1`
- **Formato de Payload:** `application/json; charset=utf-8`
- **Nomenclatura JSON:** `snake_case` em todos os campos de request e response.
- **Timestamps:** ISO 8601 em UTC (ex.: `2026-11-21T22:15:00Z`).
- **Idioma:** Chaves JSON e códigos internos (`error.code`) em inglês; mensagens voltadas ao usuário final (`error.message`, `detail`) em **português do Brasil (PT-BR)**.

### 1.1. Headers Padrão
| Header | Obrigatório? | Descrição |
| :--- | :---: | :--- |
| `Content-Type: application/json` | Sim (em `POST`/`PATCH`) | Tipo de mídia das requisições à API. |
| `Authorization: Bearer <access_token>` | Rotas autenticadas | Token JWT de acesso (TTL: 15 minutos). |
| `Cookie: clipai_refresh_token=<token>` | `/auth/refresh` e `/auth/logout` | Cookie `HttpOnly; Secure; SameSite=Lax; Path=/api/v1/auth`. |
| `X-Bot-Api-Key: <bot_api_key>` | Rotas `/api/v1/bot/*` | Chave compartilhada de serviço (`BOT_API_KEY`) para o bot oficial do Discord. |
| `X-Admin-Step-Up: <step_up_token>` | Rotas `/api/v1/admin/*` (exceto `/step-up`) | JWT assinado de curta duração (TTL: 30 segundos, `purpose: "admin_step_up"`) emitido após verificação 2FA TOTP do administrador. |

### 1.2. Envelope Padronizado de Paginação
Todas as rotas de listagem aceitam os query params `page` (default: `1`, mín: `1`) e `page_size` (default: `20`, mín: `1`, máx: `50`) e retornam:

```json
{
  "items": [],
  "page": 1,
  "page_size": 20,
  "total": 142,
  "total_pages": 8
}
```

### 1.3. Formato Padronizado de Erro
Qualquer resposta com status `4xx` ou `5xx` segue estritamente este contrato:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Os dados enviados são inválidos. Verifique os campos e tente novamente.",
    "details": [
      {
        "field": "video_size_bytes",
        "message": "O arquivo de vídeo não pode ultrapassar 100 MB."
      }
    ],
    "request_id": "req_01JDF8K2M4N6P8Q0R2S4T6V8X0"
  }
}
```

#### Catálogo de Códigos de Erro (`error.code`)
| HTTP Status | `error.code` | Mensagem Padrão (PT-BR) |
| :---: | :--- | :--- |
| `400` | `BAD_REQUEST` | `"Não foi possível processar a requisição."` |
| `400` | `UPLOAD_VERIFICATION_FAILED` | `"Não foi possível confirmar o envio do arquivo no servidor de mídia."` |
| `400` | `INVALID_2FA_CODE` | `"Código de verificação 2FA ou código de backup inválido."` |
| `400` | `INVALID_DESKTOP_CODE` | `"Código de autorização desktop inválido, expirado ou já utilizado."` |
| `400` | `DISCORD_OAUTH_FAILED` | `"Código de autorização do Discord inválido ou expirado."` |
| `400` | `PASSWORD_REQUIRED_BEFORE_UNLINK` | `"Você não possui uma senha cadastrada. Defina uma senha antes de desvincular o Discord para não perder o acesso à sua conta."` |
| `401` | `INVALID_CREDENTIALS` | `"E-mail ou senha incorretos."` |
| `401` | `TOKEN_EXPIRED` | `"Sua sessão expirou. Faça login novamente."` |
| `401` | `INVALID_TOKEN` | `"Token de autenticação inválido ou revogado."` |
| `403` | `EMAIL_NOT_VERIFIED` | `"Confirme seu endereço de e-mail antes de realizar esta ação."` |
| `403` | `FORBIDDEN` | `"Você não tem permissão para acessar ou alterar este recurso."` |
| `403` | `ADMIN_2FA_NOT_ENABLED` | `"Ative o 2FA na sua conta antes de aceder ao painel administrativo."` |
| `403` | `INVALID_ADMIN_2FA_CODE` | `"Código 2FA inválido ou expirado."` |
| `403` | `ADMIN_STEP_UP_REQUIRED` | `"Verificação 2FA obrigatória ou sessão administrativa expirada."` (ou `"Sessão administrativa expirada."` em `/admin/step-up/refresh`) |
| `404` | `RESOURCE_NOT_FOUND` | `"O recurso solicitado não foi encontrado."` |
| `409` | `CONFLICT` | `"Já existe um registro com os dados informados."` |
| `409` | `COLLECTION_LIMIT_REACHED` | `"Você atingiu o limite máximo de 20 coleções."` |
| `413` | `FILE_TOO_LARGE` | `"O tamanho do arquivo excede o limite máximo permitido."` |
| `415` | `UNSUPPORTED_MEDIA_TYPE` | `"Formato de arquivo não suportado. Use apenas MP4 ou WebM."` |
| `422` | `VALIDATION_ERROR` | `"Os dados enviados são inválidos. Verifique os campos e tente novamente."` |
| `429` | `RATE_LIMIT_EXCEEDED` | `"Muitas tentativas em sequência. Aguarde alguns instantes e tente novamente."` |
| `500` | `INTERNAL_SERVER_ERROR` | `"Ocorreu um erro interno inesperado. Tente novamente mais tarde."` |
| `502` | `WATERMARK_PROCESSING_FAILED` | `"Não foi possível gerar o vídeo com marca d'água no momento. Tente novamente mais tarde."` |
| `502` / `503` | `STORAGE_UNAVAILABLE` | `"Não foi possível consultar o servidor de mídia no momento."` |
| `503` | `WATERMARK_PROCESSING_UNAVAILABLE` | `"O serviço de processamento de vídeo está temporariamente indisponível. Tente novamente mais tarde."` |

---

## 2. Fluxo Sequencial de Upload via Presigned URL (Cloudflare R2)

Os arquivos de vídeo e thumbnail **nunca trafegam pelo servidor FastAPI**. O fluxo obrigatório em 3 fases está ilustrado abaixo:

```mermaid
sequenceDiagram
    autonumber
    actor User as Usuário (clipai-web)
    participant API as FastAPI (clipai-api)
    participant DB as PostgreSQL
    participant R2 as Cloudflare R2 (S3 API)

    User->>User: Seleciona vídeo (.mp4/.webm <= 100MB, <= 120s) e extrai metadados + thumbnail
    User->>API: POST /api/v1/clips/upload-url (Bearer JWT + metadados JSON)
    API->>API: Valida MIME types, tamanho (<= 100MB), duração (<= 120s) e email verificado
    API->>DB: INSERT INTO clips (status = 'pending_upload', technical_metadata, ...)
    API->>R2: Gera Presigned PUT URLs (vídeo + thumbnail, TTL = 900s, Content-Type/Length fixos)
    API-->>User: 201 Created (clip_id, video_upload_url, thumbnail_upload_url, expires_in)

    par Upload Direto do Vídeo
        User->>R2: PUT video_upload_url (Binary Stream, Content-Type: video/mp4)
        R2-->>User: 200 OK (ETag)
    and Upload Direto da Thumbnail
        User->>R2: PUT thumbnail_upload_url (Binary Stream, Content-Type: image/webp)
        R2-->>User: 200 OK (ETag)
    end

    User->>API: POST /api/v1/clips/{clip_id}/confirm-upload (Bearer JWT)
    API->>DB: SELECT clip WHERE id = clip_id AND user_id = current_user.id
    API->>R2: HeadObject (video_object_key) & HeadObject (thumbnail_object_key)
    alt Objetos existem e tamanhos conferem
        R2-->>API: 200 OK (ContentLength, ContentType)
        API->>DB: UPDATE clips SET status = 'ready', updated_at = now()
        API-->>User: 200 OK (ClipResponse completo com URLs públicas de reprodução)
    else Objeto ausente ou tamanho divergente
        R2-->>API: 404 Not Found / Divergência de tamanho
        API->>DB: UPDATE clips SET status = 'failed', updated_at = now()
        API-->>User: 400 Bad Request (UPLOAD_VERIFICATION_FAILED)
    end
```

---

## 3. Endpoints — Healthcheck

### `GET /api/v1/health`
Verifica a disponibilidade da API e a conectividade com o PostgreSQL.
- **Auth:** Público
- **Response `200 OK`:**
```json
{
  "status": "ok",
  "version": "1.0.0",
  "database": "connected"
}
```

---

## 4. Endpoints — Autenticação (`/api/v1/auth`)

### 4.1. `POST /api/v1/auth/register`
Registra um novo usuário e dispara o e-mail de confirmação via Resend. Se `invite_code` opcional for informado e corresponder a um usuário ativo, cria automaticamente uma amizade com `status = "accepted"` e gera uma notificação `friend_accepted` para quem convidou (códigos inexistentes são ignorados sem impedir o cadastro).
- **Auth:** Público (Rate limit: 5 req/min por IP)
- **Request Body:**
```json
{
  "username": "fallen_br",
  "email": "gabriel@exemplo.com.br",
  "password": "StrongPassword!2026",
  "display_name": "Gabriel Toledo",
  "invite_code": "xK9mP2qR7zAb"
}
```
- **Response `201 Created`:**
```json
{
  "message": "Cadastro realizado com sucesso. Verifique sua caixa de entrada para confirmar seu e-mail.",
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "email": "gabriel@exemplo.com.br",
    "display_name": "Gabriel Toledo",
    "is_email_verified": false,
    "is_2fa_enabled": false,
    "created_at": "2026-11-21T22:00:00Z"
  }
}
```
- **Erros:** `409 CONFLICT` (e-mail ou username já em uso), `422 VALIDATION_ERROR`.

---

### 4.2. `POST /api/v1/auth/verify-email`
Confirma o e-mail do usuário a partir do token enviado por e-mail.
- **Auth:** Público
- **Request Body:**
```json
{
  "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
}
```
- **Response `200 OK`:**
```json
{
  "message": "E-mail confirmado com sucesso. Sua conta está pronta para uso."
}
```
- **Erros:** `400 INVALID_TOKEN`, `401 TOKEN_EXPIRED`.

---

### 4.3. `POST /api/v1/auth/resend-verification`
Reenvia o e-mail de confirmação caso a conta ainda não esteja verificada.
- **Auth:** Público (Rate limit: 3 req/15min por IP/e-mail)
- **Request Body:**
```json
{
  "email": "gabriel@exemplo.com.br"
}
```
- **Response `200 OK`:**
```json
{
  "message": "Se o e-mail estiver cadastrado e pendente de confirmação, um novo link foi enviado."
}
```

---

### 4.4. `POST /api/v1/auth/login`
Autentica o usuário. Aceita o campo opcional `remember_me` (`boolean`, default `false`) para controlar a persistência da sessão:
- **`remember_me = false` (padrão):** cria o registro em `refresh_tokens` com TTL de **24 horas** e define `clipai_refresh_token` como **Session Cookie** (`HttpOnly; Secure; SameSite=Lax; Path=/api/v1/auth`, sem `Max-Age` nem `Expires`).
- **`remember_me = true`:** cria o registro em `refresh_tokens` com TTL de **30 dias** e define `clipai_refresh_token` como **Cookie Persistente** (`HttpOnly; Secure; SameSite=Lax; Path=/api/v1/auth; Max-Age=2592000`).

Quando `is_2fa_enabled = false`, retorna o `access_token` no corpo JSON e define o cookie `clipai_refresh_token`. Quando `is_2fa_enabled = true`, **não emite** tokens de sessão ainda e retorna o desafio 2FA (`requires_2fa: true` + `challenge_token` de 5 minutos, que carrega a claim `remember_me` para ser aplicada na etapa `/2fa/verify-login`).
- **Auth:** Público (Rate limit: 10 req/min por IP + e-mail)
- **Request Body:**
```json
{
  "email": "gabriel@exemplo.com.br",
  "password": "StrongPassword!2026",
  "remember_me": false
}
```
- **Response `200 OK` (Sem 2FA ativo):**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer",
  "expires_in": 900,
  "requires_2fa": false,
  "challenge_token": null,
  "temp_2fa_token": null,
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "email": "gabriel@exemplo.com.br",
    "display_name": "Gabriel Toledo",
    "avatar_url": null,
    "avatar_source": "none",
    "discord_linked": false,
    "discord_username": null,
    "is_email_verified": true,
    "is_2fa_enabled": false,
    "is_admin": false,
    "has_password": true,
    "collections_visibility": "public"
  }
}
```
- **Response `200 OK` (Desafio quando `is_2fa_enabled = true`):**
```json
{
  "access_token": null,
  "token_type": "bearer",
  "expires_in": 300,
  "requires_2fa": true,
  "challenge_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "temp_2fa_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "email": "gabriel@exemplo.com.br",
    "display_name": "Gabriel Toledo",
    "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400/avatar-123.webp",
    "avatar_source": "custom",
    "discord_linked": true,
    "discord_username": "fallen_disc",
    "is_email_verified": true,
    "is_2fa_enabled": true,
    "is_admin": false,
    "has_password": true,
    "collections_visibility": "public"
  }
}
```

---

### 4.5. `POST /api/v1/auth/refresh`
Rotaciona o Refresh Token lido do cookie `clipai_refresh_token`, revoga o anterior, preserva o valor `remember_me` da sessão (mantendo **Session Cookie** de 24h ou **Cookie Persistente** de 30 dias com `Max-Age=2592000`), emite o novo cookie `HttpOnly` e retorna um novo `access_token`.
- **Auth:** Cookie `clipai_refresh_token`
- **Request Body:** Nenhum
- **Response `200 OK`:**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "token_type": "bearer",
  "expires_in": 900
}
```
- **Erros:** `401 INVALID_TOKEN` (inclusive quando detectado reuso de token já rotacionado, revogando toda a `family_id`).

---

### 4.6. `POST /api/v1/auth/logout`
Revoga o Refresh Token atual no banco de dados e limpa o cookie `clipai_refresh_token` (`Max-Age=0`).
- **Auth:** Cookie `clipai_refresh_token` (ou Bearer JWT)
- **Response `204 No Content`**

---

### 4.7. `POST /api/v1/auth/forgot-password`
Envia e-mail transacional via Resend com link de recuperação de senha (TTL: 30 minutos).
- **Auth:** Público (Rate limit: 3 req/15min por IP)
- **Request Body:**
```json
{
  "email": "gabriel@exemplo.com.br"
}
```
- **Response `200 OK`:**
```json
{
  "message": "Se o endereço de e-mail estiver cadastrado, enviamos as instruções para redefinir sua senha."
}
```

---

### 4.8. `POST /api/v1/auth/reset-password`
Redefine a senha do usuário usando o token recebido por e-mail e revoga todas as sessões (`refresh_tokens`) existentes.
- **Auth:** Público
- **Request Body:**
```json
{
  "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "new_password": "NewStrongPassword!2026"
}
```
- **Response `200 OK`:**
```json
{
  "message": "Sua senha foi redefinida com sucesso. Faça login com a nova senha."
}
```

---

### 4.9. `GET /api/v1/auth/me`
Retorna os dados completos do perfil do usuário autenticado (mesmo contrato de `GET /api/v1/users/me`).
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK`:** Objeto `UserMeResponse`.

---

### 4.10. `GET /api/v1/auth/discord/url`
Gera a URL oficial de autorização do Discord OAuth2 (`scopes: identify email`) com token `state` assinado (JWT de 10 minutos contendo `mode` e `user_id` quando `mode=link`) para proteção contra CSRF.
- **Auth:** Público quando `mode=login`; Bearer JWT obrigatório quando `mode=link`
- **Query Params:** `mode` (`login` ou `link`, default: `login`)
- **Response `200 OK`:**
```json
{
  "url": "https://discord.com/api/oauth2/authorize?client_id=...&redirect_uri=...&response_type=code&scope=identify+email&state=eyJ...",
  "authorization_url": "https://discord.com/api/oauth2/authorize?client_id=...&redirect_uri=...&response_type=code&scope=identify+email&state=eyJ...",
  "state": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "mode": "login"
}
```

---

### 4.11. `POST /api/v1/auth/discord/callback`
Valida o token `state` de CSRF, troca o `code` de autorização na API v10 do Discord e consulta `/users/@me`.
- **Modo `link` (usuário autenticado):** valida que o `discord_id` não pertence a outra conta (`409 CONFLICT`), vincula os metadados do Discord e, se o usuário ainda não possuir avatar customizado, define automaticamente `avatar_source = "discord"`.
- **Modo `login`:**
  - Se o `discord_id` já estiver vinculado, autentica o usuário (respeitando o desafio 2FA caso `is_2fa_enabled = true`).
  - Se não estiver vinculado, verifica se existe conta com o mesmo e-mail: faz vínculo automático somente se o e-mail no Discord estiver `verified: true` e a conta local já estiver verificada; caso contrário, cria uma nova conta com `username` único normalizado e `avatar_source = "discord"`.
- **Auth:** Opcional (Rate limit: 10 req/min por IP)
- **Request Body:**
```json
{
  "code": "NhhvTDYsFcdgNLJh...",
  "state": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."
}
```
- **Response `200 OK`:** Objeto `DiscordCallbackResponse` (estende `LoginResponse` com `mode`, `linked` e `message`; em `mode="login"`, adota `remember_me = true` por padrão, emitindo cookie `HttpOnly` persistente de 30 dias com `Max-Age=2592000` quando `requires_2fa = false`, ou propagando `remember_me = true` no `challenge_token` quando `requires_2fa = true`).

---

### 4.12. `POST /api/v1/auth/2fa/setup`
Gera um segredo Base32 aleatório (`pyotp.random_base32()`), criptografa em repouso com Fernet (`TOTP_ENCRYPTION_KEY`) e salva como pendente (mantendo `is_2fa_enabled = false` até a confirmação).
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK`:**
```json
{
  "otpauth_uri": "otpauth://totp/CLIPA%C3%8D:gabriel%40exemplo.com.br?secret=JBSWY3DPEHPK3PXP&issuer=CLIPA%C3%8D",
  "manual_secret": "JBSWY3DPEHPK3PXP",
  "secret": "JBSWY3DPEHPK3PXP",
  "issuer": "CLIPAÍ"
}
```

---

### 4.13. `POST /api/v1/auth/2fa/enable`
Valida o primeiro código TOTP de 6 dígitos (`valid_window=1`), ativa `is_2fa_enabled = true`, gera 8 códigos de backup de uso único, persiste apenas os hashes `SHA-256` em `totp_backup_codes` e retorna os códigos em texto claro **uma única vez**.
- **Auth:** Bearer JWT obrigatório
- **Request Body:**
```json
{
  "code": "482910"
}
```
- **Response `200 OK`:**
```json
{
  "is_2fa_enabled": true,
  "backup_codes": [
    "7K4M-9P2X",
    "3R8W-5N6Q",
    "9B2V-4C7Z",
    "6H3J-8L5D",
    "2F7G-6K9M",
    "8P4Q-3R7T",
    "5V9W-2X4Y",
    "4Z6B-7N3C"
  ],
  "message": "Autenticação em duas etapas ativada com sucesso. Guarde seus códigos de backup em local seguro."
}
```

---

### 4.14. `POST /api/v1/auth/2fa/disable`
Valida a senha atual do usuário (obrigatória quando `has_password = true`) + um código TOTP de 6 dígitos (ou código de backup), desativa o 2FA e limpa `totp_secret_encrypted` e `totp_backup_codes`.
- **Auth:** Bearer JWT obrigatório
- **Request Body:**
```json
{
  "code": "482910",
  "password": "StrongPassword!2026"
}
```
- **Response `200 OK`:**
```json
{
  "message": "A autenticação em duas etapas (2FA) foi desativada com sucesso."
}
```

---

### 4.15. `POST /api/v1/auth/2fa/verify-login` (alias: `/2fa/verify`)
Conclui o login em duas etapas validando o `challenge_token` (TTL: 5 minutos, `scope="2fa_challenge"`) e o código TOTP de 6 dígitos (ou consumindo um código de backup de uso único). Lê a claim `remember_me` do `challenge_token` (default `false` se ausente), emite o `access_token` definitivo e define o cookie `HttpOnly` `clipai_refresh_token` conforme a política de sessão (24h sem `Max-Age` ou 30 dias com `Max-Age=2592000`).
- **Auth:** Público (Rate limit rigoroso: 5 req/min por IP)
- **Request Body:**
```json
{
  "challenge_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "code": "482910"
}
```
- **Response `200 OK`:** Objeto `LoginResponse` completo + cookie `clipai_refresh_token`.

---

### 4.16. `POST /api/v1/auth/desktop/code`
Gera um código criptograficamente seguro (`secrets.token_urlsafe(32)`) de uso único com TTL de **60 segundos** para concluir o login fora do navegador no aplicativo nativo `clipai-desktop` (Tauri v2) via Deep Link (`clipai://auth/callback?code=<plain_code>`). O backend armazena apenas o hash SHA-256 na tabela `desktop_auth_codes`.
- **Auth:** Bearer JWT obrigatório (`get_current_user`)
- **Rate Limit:** `10 req / minuto` por `user_id`
- **Request Body:** Nenhum
- **Response `200 OK`:**
```json
{
  "code": "k9pL2mX7vQ4rT8wZ1nB6yC3fH5jK0sP8uE2aD4gN7qM",
  "expires_in": 60
}
```
- **Erros:** `401 INVALID_TOKEN`, `429 RATE_LIMIT_EXCEEDED`.

---

### 4.17. `POST /api/v1/auth/desktop/exchange`
Troca atomicamente o código temporário recebido via Deep Link (`clipai://`) por um par `access_token` + `refresh_token` no corpo JSON (sem definir cookies `HttpOnly`, mantendo os endpoints web `/auth/refresh` e `/auth/logout` estritamente baseados em cookie). O `refresh_token` emitido é persistente (`remember_me = true`, validade de 30 dias) e participa da rotação com detecção de reuso por `family_id` na tabela `refresh_tokens`.
- **Auth:** Público (Rate limit rigoroso: `5 req / minuto` por IP)
- **Request Body:**
```json
{
  "code": "k9pL2mX7vQ4rT8wZ1nB6yC3fH5jK0sP8uE2aD4gN7qM"
}
```
- **Response `200 OK`:**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh_token": "rF8mK2pQ9xL4vZ7wN1bC6yH3jT5sP0uE2aD4gM7qR9nV3wX6z",
  "token_type": "bearer",
  "expires_in": 900,
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "email": "gabriel@exemplo.com.br",
    "display_name": "Gabriel Toledo",
    "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400-e29b-41d4-a716-446655440000/avatar-a1b2c3d4.webp",
    "avatar_source": "custom",
    "has_custom_avatar": true,
    "bio": "AWPer e criador de conteúdo.",
    "collections_visibility": "public",
    "discord_linked": true,
    "discord_username": "fallen_disc",
    "discord_avatar_url": "https://cdn.discordapp.com/avatars/123456789/abcdef.png?size=256",
    "discord_linked_at": "2026-11-22T12:00:00Z",
    "is_email_verified": true,
    "is_2fa_enabled": true,
    "has_password": true,
    "created_at": "2026-11-21T22:00:00Z"
  }
}
```
- **Erros:** `400 INVALID_DESKTOP_CODE` (código inválido, expirado ou já utilizado — mensagem em PT-BR), `422 VALIDATION_ERROR`, `429 RATE_LIMIT_EXCEEDED`.

---

### 4.18. `POST /api/v1/auth/desktop/refresh`
Rotaciona o Refresh Token enviado no corpo JSON pelo aplicativo `clipai-desktop`, aplicando exatamente a mesma validação, rotação e detecção de reuso por `family_id` da tabela `refresh_tokens`. Não lê nem grava cookies `HttpOnly`.
- **Auth:** Público via `refresh_token` no corpo JSON (Rate limit: `20 req / minuto` por IP)
- **Request Body:**
```json
{
  "refresh_token": "rF8mK2pQ9xL4vZ7wN1bC6yH3jT5sP0uE2aD4gM7qR9nV3wX6z"
}
```
- **Response `200 OK`:**
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "refresh_token": "nW4pT9mQ2xK7vR1zB6cL8yH3jF5sD0uE4aG7qN2mV5wP8xZ1c",
  "token_type": "bearer",
  "expires_in": 900
}
```
- **Erros:** `401 TOKEN_EXPIRED`, `401 INVALID_TOKEN` (inclusive ao detectar reuso de token já rotacionado, revogando toda a `family_id`), `422 VALIDATION_ERROR`, `429 RATE_LIMIT_EXCEEDED`.

---

### 4.19. `POST /api/v1/auth/desktop/logout`
Revoga o Refresh Token do aplicativo `clipai-desktop` no banco de dados de forma idempotente, sem manipular cookies `HttpOnly`.
- **Auth:** Público via `refresh_token` no corpo JSON (Rate limit: `20 req / minuto` por IP)
- **Request Body:**
```json
{
  "refresh_token": "nW4pT9mQ2xK7vR1zB6cL8yH3jF5sD0uE4aG7qN2mV5wP8xZ1c"
}
```
- **Response `204 No Content`**
- **Erros:** `422 VALIDATION_ERROR`, `429 RATE_LIMIT_EXCEEDED`.

---

## 5. Endpoints — Usuários (`/api/v1/users`)

### 5.1. `GET /api/v1/users/me`
Retorna os dados completos do perfil do usuário autenticado, com `display_name` (fallback automático para `username`), `avatar_url` resolvida conforme `avatar_source`, estado do vínculo Discord, status do 2FA e indicador `has_password`.
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK` (`UserMeResponse`):**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "username": "fallen_br",
  "email": "gabriel@exemplo.com.br",
  "display_name": "Gabriel Toledo",
  "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400-e29b-41d4-a716-446655440000/avatar-a1b2c3d4.webp",
  "avatar_source": "custom",
  "has_custom_avatar": true,
  "bio": "AWPer e criador de conteúdo.",
  "collections_visibility": "public",
  "discord_linked": true,
  "discord_username": "fallen_disc",
  "discord_avatar_url": "https://cdn.discordapp.com/avatars/123456789/abcdef.png?size=256",
  "discord_linked_at": "2026-11-22T12:00:00Z",
  "is_email_verified": true,
  "is_2fa_enabled": true,
  "is_admin": false,
  "has_password": true,
  "created_at": "2026-11-21T22:00:00Z"
}
```

### 5.2. `PATCH /api/v1/users/me`
Atualiza `display_name` (até 50 caracteres), `bio` (até 240 caracteres), `avatar_source` (`custom`, `discord` ou `none`) e `collections_visibility` (`public`, `friends` ou `private` — Teto Global de visibilidade de coleções no perfil) do usuário autenticado. O campo `is_admin` nunca pode ser alterado por este endpoint.
- **Auth:** Bearer JWT obrigatório
- **Request Body:**
```json
{
  "display_name": "FalleN",
  "bio": "Professor do CS2.",
  "avatar_source": "custom",
  "collections_visibility": "friends"
}
```
- **Response `200 OK`:** Objeto `UserMeResponse` atualizado.

### 5.3. `POST /api/v1/users/me/avatar/upload-url`
Valida o MIME type (`image/jpeg`, `image/png`, `image/webp`) e o tamanho máximo (`<= 5 MB`) e gera uma Presigned `PUT` URL no Cloudflare R2 na chave `avatars/{user_id}/avatar-{uuid}.{ext}`.
- **Auth:** Bearer JWT obrigatório
- **Request Body:**
```json
{
  "mime_type": "image/webp",
  "size_bytes": 184320
}
```
- **Response `200 OK`:**
```json
{
  "avatar_key": "avatars/550e8400-e29b-41d4-a716-446655440000/avatar-9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d.webp",
  "object_key": "avatars/550e8400-e29b-41d4-a716-446655440000/avatar-9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d.webp",
  "upload_url": "https://<account_id>.r2.cloudflarestorage.com/clipai-media/avatars/550e.../avatar-9b1d....webp?X-Amz-Algorithm=AWS4-HMAC-SHA256...",
  "expires_in": 600,
  "avatar_upload": {
    "url": "https://<account_id>.r2.cloudflarestorage.com/clipai-media/avatars/550e.../avatar-9b1d....webp?X-Amz-Algorithm=AWS4-HMAC-SHA256...",
    "method": "PUT",
    "headers": {
      "Content-Type": "image/webp"
    }
  }
}
```

### 5.4. `POST /api/v1/users/me/avatar/confirm`
Verifica a existência e o tamanho do objeto enviado ao Cloudflare R2 via `HeadObject`, remove o `avatar_key` anterior do R2 (se existir), atualiza `avatar_key` e define `avatar_source = "custom"`.
- **Auth:** Bearer JWT obrigatório
- **Request Body:**
```json
{
  "avatar_key": "avatars/550e8400-e29b-41d4-a716-446655440000/avatar-9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d.webp"
}
```
- **Response `200 OK`:** Objeto `UserMeResponse` atualizado.

### 5.5. `DELETE /api/v1/users/me/discord`
Desvincula a conta do Discord do perfil do usuário autenticado.
- **Regra Crítica de Segurança:** Bloqueia com HTTP `400 PASSWORD_REQUIRED_BEFORE_UNLINK` em PT-BR caso `password_hash` seja nulo (`has_password = false`), impedindo que contas criadas via Discord fiquem sem método de login.
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK`:** Objeto `UserMeResponse` atualizado.

### 5.6. `POST /api/v1/users/me/discord/use-avatar`
Alterna `avatar_source = "discord"` para utilizar o avatar sincronizado da conta Discord vinculada.
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK`:** Objeto `UserMeResponse` atualizado.

### 5.7. `GET /api/v1/users/me/favorites`
Lista paginada dos clipes favoritados pelo usuário autenticado.
- **Auth:** Bearer JWT obrigatório
- **Query Params:** `page`, `page_size`
- **Response `200 OK`:** Envelope paginado contendo objetos `ClipSummaryResponse`.

### 5.7.1. `GET /api/v1/users/search`
Busca usuários ativos por `username`, `display_name` ou `discord_username` (case-insensitive, com suporte a prefixo `@`, excluindo o próprio usuário autenticado), retornando o estado de amizade em relação ao usuário atual sem consultas N+1.
- **Auth:** Bearer JWT obrigatório
- **Query Params:** `q` (obrigatório, 1..100 chars), `page` (default `1`), `page_size` (default `20`, máx `50`)
- **Response `200 OK`:** Envelope paginado de `UserSearchItemResponse`:
```json
{
  "items": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "username": "fallen_br",
      "display_name": "FalleN",
      "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
      "discord_linked": true,
      "discord_username": "fallen_disc",
      "friendship_status": "none",
      "friendship_id": null
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```
> Valores de `friendship_status` na busca: `"none"` | `"pending_sent"` | `"pending_received"` | `"accepted"`.

### 5.8. `GET /api/v1/users/{username}`
Retorna o perfil público de um usuário pelo `username`, incluindo `avatar_url` resolvida, indicador de vínculo com o Discord, `collections_visibility` (Teto Global do perfil), estado da amizade em relação ao visitante (`friendship_status` e `friendship_id`) e estatísticas básicas (com `collections_count` calculado conforme as coleções marcadas com `show_on_profile = true` visíveis para o visitante atual — exigindo amizade aceita para coleções com visibilidade efetiva `friends`).
- **Auth:** Opcional (Bearer JWT calcula `friendship_status`, `friendship_id` e ajusta `collections_count`)
- **Response `200 OK` (`UserPublicResponse`):**
```json
{
  "id": "550e8400-e29b-41d4-a716-446655440000",
  "username": "fallen_br",
  "display_name": "FalleN",
  "bio": "Professor do CS2.",
  "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400-e29b-41d4-a716-446655440000/avatar-9b1deb4d.webp",
  "avatar_source": "custom",
  "discord_linked": true,
  "discord_username": "fallen_disc",
  "collections_visibility": "public",
  "friendship_status": "accepted",
  "friendship_id": "a1b2c3d4-1111-2222-3333-444455556666",
  "stats": {
    "clips_count": 12,
    "total_views": 1840,
    "total_likes": 310,
    "collections_count": 3
  },
  "clips_count": 12,
  "total_views": 1840,
  "total_likes": 310,
  "collections_count": 3,
  "created_at": "2026-11-21T22:00:00Z"
}
```
> Valores de `friendship_status` no perfil: `"self"` | `"none"` | `"pending_sent"` | `"pending_received"` | `"accepted"`.

### 5.9. `GET /api/v1/users/{username}/clips`
Lista os clipes com `status = 'ready'` de um usuário. Se o solicitante for o próprio dono do perfil (autenticado via JWT), permite filtrar também seus clipes `unlisted` e `friends`; caso contrário, retorna apenas `privacy = 'public'`.
- **Auth:** Opcional (Bearer JWT expande visibilidade para o próprio autor)
- **Query Params:** `page`, `page_size`, `privacy` (opcional, apenas para o próprio autor)
- **Response `200 OK`:** Envelope paginado de `ClipSummaryResponse`.

---

## 6. Endpoints — Jogos e Tags (`/api/v1/games`, `/api/v1/tags`)

### 6.1. `GET /api/v1/games`
Lista jogos cadastrados com busca opcional por nome.
- **Auth:** Público
- **Query Params:** `q` (opcional, busca parcial por nome), `page`, `page_size`
- **Response `200 OK`:**
```json
{
  "items": [
    {
      "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
      "name": "Counter-Strike 2",
      "slug": "counter-strike-2",
      "cover_url": "https://cdn.clipai.com.br/games/cs2.webp"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```

### 6.2. `GET /api/v1/tags`
Lista as tags mais utilizadas ou filtradas por prefixo.
- **Auth:** Público
- **Query Params:** `q` (opcional), `limit` (default: `20`, máx: `50`)
- **Response `200 OK`:**
```json
{
  "items": [
    {
      "id": "2a4e6679-7425-40de-944b-e07fc1f90111",
      "name": "clutch",
      "slug": "clutch"
    }
  ]
}
```

---

## 7. Endpoints — Clipes (`/api/v1/clips`)

### 7.1. `POST /api/v1/clips/upload-url`
Valida os metadados do vídeo e da thumbnail, cria o registro `pending_upload` no banco e retorna as Presigned `PUT` URLs do Cloudflare R2.
- **Auth:** Bearer JWT obrigatório (`is_email_verified = true`)
- **Request Body:**
```json
{
  "title": "Clutch 1v4 de AWP na Mirage",
  "description": "Round decisivo na prorrogação.",
  "game_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "privacy": "public",
  "tags": ["clutch", "awp", "mirage"],
  "video_mime_type": "video/mp4",
  "video_size_bytes": 48234496,
  "duration_seconds": 34.5,
  "thumbnail_mime_type": "image/webp",
  "thumbnail_size_bytes": 184320,
  "technical_metadata": {
    "codec": "h264",
    "container": "mp4",
    "width": 1920,
    "height": 1080,
    "resolution_label": "1080p",
    "fps": 60,
    "bitrate_kbps": 11180,
    "audio_codec": "aac",
    "audio_channels": 2,
    "aspect_ratio": "16:9"
  }
}
```
- **Response `201 Created`:**
```json
{
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "slug": "xK9mP2qR7zA",
  "status": "pending_upload",
  "expires_in": 600,
  "video_upload": {
    "url": "https://<account_id>.r2.cloudflarestorage.com/clipai-media/clips/550e.../9b1d.../video.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256...",
    "method": "PUT",
    "headers": {
      "Content-Type": "video/mp4"
    }
  },
  "thumbnail_upload": {
    "url": "https://<account_id>.r2.cloudflarestorage.com/clipai-media/clips/550e.../9b1d.../thumb.webp?X-Amz-Algorithm=AWS4-HMAC-SHA256...",
    "method": "PUT",
    "headers": {
      "Content-Type": "image/webp"
    }
  }
}
```
> Nota: `thumbnail_mime_type` e `thumbnail_size_bytes` são opcionais no request; quando omitidos, `thumbnail_upload` é retornado como `null`.
- **Erros:** `403 EMAIL_NOT_VERIFIED`, `413 FILE_TOO_LARGE`, `415 UNSUPPORTED_MEDIA_TYPE`, `422 VALIDATION_ERROR`.

---

### 7.2. `POST /api/v1/clips/{clip_id}/confirm-upload` (alias: `/confirm`)
Confirma que o upload direto ao Cloudflare R2 foi concluído, executa `HeadObject` no R2 e altera o `status` do clipe de `pending_upload` para `ready`.
- **Notificação Automática via Discord Webhook Global:** Quando o clipe confirmado possui `privacy = "public"` e a variável de ambiente `DISCORD_CLIPS_WEBHOOK_URL` está configurada no servidor, agenda via `BackgroundTasks` um disparo assíncrono (timeout 5s, falhas silenciadas em log) enviando **apenas** `content` (e `username: "CLIPAÍ"`), sem `embeds`, no formato `🎬 **{author_name}** publicou um novo clipe[ de **{game_name}**]: {FRONTEND_URL}/c/{slug}`, permitindo que o Discord faça o unfurl nativo de `og:video` em `/c/{slug}`. Clipes `friends` e `unlisted` não disparam webhook.
- **Auth:** Bearer JWT obrigatório (apenas o autor do clipe)
- **Request Body:** Nenhum
- **Response `200 OK`:** Objeto `ClipDetailResponse` (ver `GET /api/v1/clips/{slug}`).
- **Erros:** `400 UPLOAD_VERIFICATION_FAILED`, `403 FORBIDDEN`, `404 RESOURCE_NOT_FOUND`.

---

### 7.2.1. `POST /api/v1/clips/{clip_id}/cancel-upload`
Cancela um upload ainda não finalizado (`status` `pending_upload` ou `failed`), remove o registro do PostgreSQL (liberando a cota de envios pendentes) e exclui eventuais objetos órfãos de vídeo e thumbnail no Cloudflare R2.
- **Auth:** Bearer JWT obrigatório (`is_email_verified = true`, apenas o autor do clipe)
- **Request Body:** Nenhum
- **Response `204 No Content`**
- **Erros:** `400 BAD_REQUEST` (clipe já está com `status = 'ready'`), `403 FORBIDDEN`, `404 RESOURCE_NOT_FOUND`.

---

### 7.3. `GET /api/v1/clips`
Lista paginada de clipes (`status = 'ready'`) com suporte a busca, filtros e regras de visibilidade:
- **Anônimo:** retorna apenas `privacy = 'public'`.
- **Autenticado:** retorna `public`, clipes `friends` apenas de autores com amizade aceita (`friendships.status = 'accepted'`) e os próprios clipes (`public`, `friends`, `unlisted`).
- **Com `mine=true` (autenticado obrigatório):** retorna todos os clipes `ready` do usuário autenticado (`public`, `friends` e `unlisted`).
- **Auth:** Opcional (obrigatório quando `mine=true`)
- **Query Params:**
  - `q` (opcional): Busca textual em `title`, `description` e nome do jogo
  - `game` (opcional): Filtra por UUID ou `slug` do jogo
  - `game_slug` (opcional): Filtra pelo slug do jogo
  - `game_id` (opcional): Filtra pelo UUID do jogo
  - `tag` (opcional): Filtra pelo slug da tag
  - `author` (opcional): Filtra pelo `username` do autor
  - `mine` (opcional, default `false`): Lista apenas clipes do usuário autenticado
  - `favorited` (opcional, default `false`): Lista apenas clipes favoritados pelo usuário autenticado (requer auth)
  - `collection_id` (opcional): Filtra clipes pertencentes à coleção informada
  - `sort` (opcional): `recent` (default), `popular`, `featured` (destaques ranqueados por `favorites * 2 + likes`, exigindo ao menos 1 interação) ou `most_viewed` (mais vistos com `views > 0`)
  - `period` (opcional): `7d`, `30d` ou `all` (default `all`) — janela temporal de engajamento (`clip_likes`, `clip_favorites`, `clip_views`) para `featured` e `most_viewed`, ou data de criação (`clips.created_at`) para `recent` e `popular`
  - `page` (default: `1`), `page_size` (default: `20`, máx: `50`)
- **Response `200 OK`:**
```json
{
  "items": [
    {
      "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "slug": "xK9mP2qR7zA",
      "title": "Clutch 1v4 de AWP na Mirage",
      "privacy": "public",
      "video_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../video.mp4",
      "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
      "file_size_bytes": 48234496,
      "duration_seconds": 34.5,
      "technical_metadata": {
        "codec": "h264",
        "container": "mp4",
        "width": 1920,
        "height": 1080,
        "resolution_label": "1080p",
        "fps": 60,
        "bitrate_kbps": 11180,
        "audio_codec": "aac",
        "audio_channels": 2,
        "aspect_ratio": "16:9",
        "mime_type": "video/mp4"
      },
      "views_count": 128,
      "likes_count": 24,
      "favorites_count": 7,
      "is_liked": false,
      "is_favorited": false,
      "is_liked_by_me": false,
      "is_favorited_by_me": false,
      "is_top_highlight": true,
      "author": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fallen_br",
        "display_name": "FalleN",
        "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
        "discord_linked": true,
        "discord_username": "fallen_disc",
        "is_2fa_enabled": true,
        "has_password": true
      },
      "game": {
        "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
        "name": "CS2",
        "slug": "cs2"
      },
      "tags": ["clutch", "awp", "mirage"],
      "created_at": "2026-11-21T22:05:00Z"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```
> **Restrição de Privacidade de Metadados Técnicos:** Os campos `file_size_bytes` e `technical_metadata` são retornados **exclusivamente para o proprietário do clipe** (`current_user.id == clip.user_id`). Para terceiros autenticados e visitantes anônimos, ambos os campos são retornados como `null` (mantendo `duration_seconds` disponível para player e cards).

---

### 7.3.1. `GET /api/v1/clips/random`
Sorteia aleatoriamente **1 clipe** público e pronto (`status = 'ready'` e `privacy = 'public'`) no PostgreSQL (`ORDER BY RANDOM() LIMIT 1`).
- **Auth:** Opcional (visitantes anônimos acessam normalmente; Bearer JWT calcula apenas `is_liked_by_me`, `is_favorited_by_me` e exibe `file_size_bytes`/`technical_metadata` se for o próprio autor)
- **Query Params:**
  - `game` (opcional): Filtra por `slug`, nome parcial (case-insensitive) ou UUID do jogo
  - `exclude_id` (opcional): UUID de um clipe a excluir do sorteio (evita repetição em sequência)
- **Response `200 OK`:** Objeto `ClipDetailResponse` (ver `GET /api/v1/clips/{slug}`).
- **Erros:** `404 RESOURCE_NOT_FOUND` (`"Nenhum clipe público disponível foi encontrado."`), `422 VALIDATION_ERROR`.

---

### 7.4. `GET /api/v1/clips/{slug}` (também aceita `clip_id` UUID)
Retorna os detalhes completos de um clipe (`status = 'ready'`), respeitando sua configuração de `privacy`:
- `public` e `unlisted`: acessíveis por qualquer pessoa com o link.
- `friends`: acessível apenas para o **dono** ou usuários com amizade aceita (`friendships.status = 'accepted'`). Anônimos recebem `401 INVALID_TOKEN`; usuários logados não-amigos recebem `403 FORBIDDEN` (`"Este conteúdo é visível apenas para amigos."`).
- Clipes `pending_upload` ou `failed` nunca são expostos para terceiros (`404 RESOURCE_NOT_FOUND`).
- **Auth:** Opcional (obrigatório para visualizar clipes `friends`)
- **Response `200 OK` (`ClipDetailResponse`):**
```json
{
  "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "slug": "xK9mP2qR7zA",
  "title": "Clutch 1v4 de AWP na Mirage",
  "description": "Round decisivo na prorrogação.",
  "status": "ready",
  "privacy": "public",
  "video_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../video.mp4",
  "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
  "file_size_bytes": 48234496,
  "duration_seconds": 34.5,
  "mime_type": "video/mp4",
  "video_width": 1920,
  "video_height": 1080,
  "technical_metadata": {
    "codec": "h264",
    "container": "mp4",
    "width": 1920,
    "height": 1080,
    "resolution_label": "1080p",
    "fps": 60,
    "bitrate_kbps": 11180,
    "audio_codec": "aac",
    "audio_channels": 2,
    "aspect_ratio": "16:9"
  },
  "views_count": 128,
  "likes_count": 24,
  "favorites_count": 7,
  "is_liked_by_me": true,
  "is_favorited_by_me": false,
  "author": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "display_name": "FalleN",
    "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp"
  },
  "game": {
    "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
    "name": "CS2",
    "slug": "cs2"
  },
  "tags": ["clutch", "awp", "mirage"],
  "created_at": "2026-11-21T22:05:00Z",
  "updated_at": "2026-11-21T22:06:10Z"
}
```
> **Restrição de Privacidade de Metadados Técnicos vs. Dimensões OpenGraph:** Os campos `file_size_bytes` e `technical_metadata` continuam retornados **apenas para o proprietário do clipe** (`null` para terceiros autenticados e visitantes anônimos). Já `video_width` e `video_height` (`integer | null`, extraídos de `technical_metadata`) são expostos publicamente em `ClipDetailResponse` para que o `clipai-web` gere as tags OpenGraph (`og:video:width`, `og:video:height`) na proporção correta (horizontal ou vertical), mantendo `duration_seconds` também público.

---

### 7.5. `PATCH /api/v1/clips/{clip_id}`
Atualiza título, descrição, jogo, privacidade ou tags de um clipe pertencente ao usuário.
- **Auth:** Bearer JWT obrigatório (apenas o autor do clipe)
- **Request Body:**
```json
{
  "title": "Clutch 1v4 de AWP na Mirage (OT)",
  "description": "Round decisivo na prorrogação da Mirage.",
  "game_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "privacy": "unlisted",
  "tags": ["clutch", "awp", "cs2"]
}
```
- **Response `200 OK`:** `ClipDetailResponse` atualizado.

---

### 7.6. `DELETE /api/v1/clips/{clip_id}`
Remove o clipe do banco de dados e exclui os objetos de vídeo e thumbnail correspondentes no Cloudflare R2.
- **Auth:** Bearer JWT obrigatório (apenas o autor do clipe)
- **Response `204 No Content`**

---

### 7.7. `POST /api/v1/clips/{clip_id}/views` (alias: `/view`)
Registra uma visualização no clipe e incrementa `views_count` atomicamente.
- **Auth:** Opcional (Rate limit: 1 incremento por IP/usuário por `clip_id` a cada 10 minutos)
- **Response `200 OK`:**
```json
{
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "views_count": 129
}
```

---

### 7.8. Curtidas e Favoritos em Clipes
- **`POST /api/v1/clips/{clip_id}/like`** — Curte o clipe (idempotente). Auth: Bearer JWT (`is_email_verified = true`).
- **`DELETE /api/v1/clips/{clip_id}/like`** — Remove a curtida (idempotente). Auth: Bearer JWT.
  - **Response `200 OK` (ambos):**
```json
{
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "liked": true,
  "is_liked_by_me": true,
  "likes_count": 25
}
```
- **`POST /api/v1/clips/{clip_id}/favorite`** — Favorita o clipe (idempotente). Auth: Bearer JWT (`is_email_verified = true`).
- **`DELETE /api/v1/clips/{clip_id}/favorite`** — Remove dos favoritos (idempotente). Auth: Bearer JWT.
  - **Response `200 OK` (ambos):**
```json
{
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "favorited": true,
  "is_favorited_by_me": true,
  "favorites_count": 8
}
```

---

### 7.9. `POST /api/v1/clips/{clip_id}/telemetry`
Registra ou atualiza de forma idempotente (upsert por `(clip_id, session_token)`) uma sessão de visualização e seus checkpoints de retenção em múltiplos de 10%. Aceita apenas clipes com `status = 'ready'` e respeita a privacidade do clipe (`friends` exige autenticação).
- **Auth:** Opcional (Rate limit: 30 req/min por `(user_id ou IP) + clip_id`)
- **Request Body:**
```json
{
  "session_token": "8d7a6f30-5a4c-4c3b-9b7a-1c2d3e4f5a6b",
  "watched_seconds": 27.5,
  "max_progress_pct": 92,
  "reached_buckets": [0, 10, 20, 30, 40, 50, 60, 70, 80, 90]
}
```
> Regras de validação e merge:
> - `session_token` deve ser um UUID válido gerado no cliente.
> - `watched_seconds` (`>= 0`) é limitado com segurança no servidor a `duration_seconds * 3`.
> - `reached_buckets` aceita exclusivamente múltiplos de 10 entre `0` e `100`.
> - Em envios subsequentes para o mesmo `(clip_id, session_token)`, faz a união ordenada de `reached_buckets`, mantém `max(watched_seconds)` e `max(max_progress_pct)`, e recalcula `completed = (max_progress_pct >= 90)`.
- **Response `200 OK`:**
```json
{
  "session_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "session_token": "8d7a6f30-5a4c-4c3b-9b7a-1c2d3e4f5a6b",
  "watched_seconds": 27.5,
  "max_progress_pct": 92,
  "reached_buckets": [0, 10, 20, 30, 40, 50, 60, 70, 80, 90],
  "completed": true
}
```

---

### 7.10. `POST /api/v1/clips/{clip_id}/report` (legado) e `POST /api/v1/clips/{clip_id}/reports`
Registra uma denúncia contra um clipe pronto (`status = 'ready'`) e visível ao usuário. Impede autodenúncia (`400`), retorna `404` para clipes inexistentes, não prontos ou restritos a amigos quando o solicitante não é amigo do autor, e bloqueia duplicidade enquanto já existir uma denúncia `pending` do mesmo usuário para o mesmo clipe (`409`).

- **Valores aceitos em `reason`:** `"spam"`, `"harassment"`, `"hate_speech"`, `"inappropriate_content"`, `"copyright"` ou `"other"`.
- **`description`:** opcional (máx. 500 caracteres, sanitizada com `.strip()`). Quando `reason = "other"`, é **obrigatória** com mínimo de **5 caracteres** após `.strip()` (`422` caso contrário).

#### `POST /api/v1/clips/{clip_id}/reports` (recomendado)
- **Auth:** Bearer JWT obrigatório (Rate limit: `5 req / 15 minutos` por `user_id`)
- **Request Body:**
```json
{
  "reason": "hate_speech",
  "description": "Conteúdo ofensivo no áudio do clipe."
}
```
- **Response `201 Created` (`ClipReportPublicResponse` — apenas campos seguros do registro):**
```json
{
  "id": "d4e5f6a7-1111-2222-3333-444455556666",
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "reason": "hate_speech",
  "description": "Conteúdo ofensivo no áudio do clipe.",
  "status": "pending",
  "created_at": "2026-12-18T15:30:00Z"
}
```
- **Erros:** `400 BAD_REQUEST` (autodenúncia: `"Você não pode denunciar o próprio clipe."`), `401 INVALID_TOKEN`, `404 RESOURCE_NOT_FOUND` (clipe inexistente, não pronto ou não visível), `409 CONFLICT` (já existe denúncia pendente deste usuário para o clipe), `422 VALIDATION_ERROR`, `429 RATE_LIMIT_EXCEEDED`.

#### `POST /api/v1/clips/{clip_id}/report` (compatibilidade)
- **Auth:** Bearer JWT obrigatório (`is_email_verified = true`, Rate limit: `5 req / 15 minutos` por `user_id`)
- **Response `201 Created` (`ClipReportCreateResponse`):** inclui adicionalmente `clip_title_snapshot`, `clip_slug_snapshot` e `message`.
- **Erros:** os mesmos acima, além de `403 EMAIL_NOT_VERIFIED`.

---

### 7.11. Reações na Timeline (`/api/v1/clips/{clip_id}/timeline-reactions`)
Permite consultar e alternar (toggle) reações rápidas por segundo na timeline de um clipe pronto (`status = 'ready'`, estilo SoundCloud), aceitando exclusivamente os 10 emojis permitidos `("🔥", "💀", "😂", "🎯", "🤯", "👏", "👑", "😱", "😭", "💯")`.

#### 7.11.1. `GET /api/v1/clips/{clip_id}/timeline-reactions`
Retorna as reações agregadas por `(timestampSeconds, emoji)`, ordenadas por `timestampSeconds` ascendente e `count` descendente. Quando autenticado via Bearer JWT válido, preenche `userReacted` para cada item.
- **Auth:** Opcional (Bearer JWT preenche `userReacted`; respeita privacidade `friends` do clipe)
- **Response `200 OK` (`ClipTimelineReactionsListResponse` — `camelCase`):**
```json
{
  "clipId": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "totalCount": 14,
  "items": [
    {
      "timestampSeconds": 12,
      "emoji": "🔥",
      "count": 5,
      "userReacted": true
    },
    {
      "timestampSeconds": 12,
      "emoji": "💀",
      "count": 2,
      "userReacted": false
    }
  ]
}
```
- **Erros:** `403 FORBIDDEN` (clipe restrito a amigos sem acesso), `404 RESOURCE_NOT_FOUND` (clipe inexistente ou não pronto).

#### 7.11.2. `POST /api/v1/clips/{clip_id}/timeline-reactions`
Realiza toggle atômico da reação do usuário autenticado em `(clip_id, timestamp_seconds, emoji)`: se já existir, remove (`active: false`); caso contrário, cria (`active: true`). Rejeita `timestampSeconds < 0`, emojis fora de `("🔥", "💀", "😂", "🎯", "🤯", "👏", "👑", "😱", "😭", "💯")` e `timestampSeconds > ceil(duration_seconds)` com HTTP `422`.
- **Auth:** Bearer JWT obrigatório
- **Request Body (`camelCase`):**
```json
{
  "timestampSeconds": 12,
  "emoji": "🔥"
}
```
- **Response `200 OK` (`ClipTimelineReactionToggleResponse` — `camelCase`):**
```json
{
  "active": true,
  "timestampSeconds": 12,
  "emoji": "🔥",
  "count": 6
}
```
- **Erros:** `401 INVALID_TOKEN` (usuário não autenticado), `403 FORBIDDEN` (clipe restrito a amigos sem acesso), `404 RESOURCE_NOT_FOUND` (clipe inexistente ou não pronto), `422 VALIDATION_ERROR` (emoji inválido, `timestampSeconds` negativo ou acima de `ceil(duration_seconds)`).

---

### 7.12. `GET /api/v1/clips/{clip_id}/download`
Baixa o clipe em formato MP4 com a marca d'água oficial da **CLIPAÍ** (transparência discreta de ~40% + sombra suave) gravada permanentemente no vídeo via FFmpeg (`scale2ref` + `overlay`, `libx264`, `-preset veryfast`, `-crf 22`, `-pix_fmt yuv420p`, `-c:a copy`, `-movflags +faststart`).
- **Query Params (opcionais e retrocompatíveis):**
  - `position` (`"top-left"` | `"top-center"` | `"top-right"` | `"middle-left"` | `"center"` | `"middle-right"` | `"bottom-left"` | `"bottom-center"` | `"bottom-right"`, default: `"bottom-left"`): posição na grade 3×3 com margem proporcional (`2.5%` da largura):
    - `top-left`: `x=W*0.025:y=W*0.025`
    - `top-center`: `x=(W-w)/2:y=W*0.025`
    - `top-right`: `x=W-w-W*0.025:y=W*0.025`
    - `middle-left`: `x=W*0.025:y=(H-h)/2`
    - `center`: `x=(W-w)/2:y=(H-h)/2`
    - `middle-right`: `x=W-w-W*0.025:y=(H-h)/2`
    - `bottom-left`: `x=W*0.025:y=H-h-W*0.025`
    - `bottom-center`: `x=(W-w)/2:y=H-h-W*0.025`
    - `bottom-right`: `x=W-w-W*0.025:y=H-h-W*0.025`
  - `variant` (`"full"` | `"icon"`, default: `"full"`): `"full"` usa emblema + wordmark **CLIPAÍ** (`app/assets/clipai-watermark.png`); `"icon"` usa apenas o emblema triangular oficial (`app/assets/clipai-watermark-icon.png`).
  - `include_username` (`boolean`, default: `false`): quando `true`, compõe `@<clip.author.username>` via Pillow (em Bebas Neue, opacidade ~40% com drop-shadow) empilhado abaixo da marca d'água num PNG temporário passado ao filtro `overlay`, alinhado à esquerda, ao centro ou à direita conforme a coluna de `position`.
- **Cache, `ETag` e Concorrência:** O resultado é armazenado em cache no Cloudflare R2 em `watermarked/{version}/{variant}/{position}/{username|none}/{clip_id}.mp4` (onde `version` inclui o hash SHA-256 curto do PNG base), evitando colisões entre combinações e reprocessamento em downloads subsequentes. Um lock assíncrono em memória por chave de cache impede execuções paralelas duplicadas do FFmpeg para a mesma variante.
- **Preservação do Player Web:** O campo `video_url` original do clipe permanece intacto, evitando sobreposição duplicada de marca d'água no player web.
- **Auth:** Opcional (Bearer JWT necessário para clipes com `privacy = 'friends'`; respeita as mesmas regras de visibilidade do clipe)
- **Response `200 OK` (Streaming binário `video/mp4`):**
  - `Content-Type: video/mp4`
  - `Content-Disposition: attachment; filename="clipai-{clip_id}.mp4"`
  - `Content-Length: <tamanho_em_bytes>` (quando disponível no storage)
  - `Cache-Control: private, no-cache`
  - `ETag: "<version>-<variant>-<position>-<username|none>"`
- **Erros:**
  - `403 FORBIDDEN` (clipe restrito a amigos sem permissão)
  - `404 RESOURCE_NOT_FOUND` (clipe inexistente ou com `status != 'ready'`)
  - `422 VALIDATION_ERROR` (`position` ou `variant` fora dos valores aceitos)
  - `502 WATERMARK_PROCESSING_FAILED` (falha ou timeout na codificação FFmpeg)
  - `502` / `503 STORAGE_UNAVAILABLE` (indisponibilidade temporária do Cloudflare R2)
  - `503 WATERMARK_PROCESSING_UNAVAILABLE` (binário `ffmpeg` ou asset PNG indisponível no servidor)

---

## 8. Endpoints — Coleções (`/api/v1/collections`)

> **Regra de Privacidade em Dois Níveis (Teto Global / Master Switch):**
> A visibilidade efetiva de uma coleção é sempre a opção mais restritiva entre o teto global do dono (`users.collections_visibility`) e a privacidade individual da coleção (`collections.privacy`), seguindo o ranking `private (0) < friends (1) < public (2)`:
> `effective_privacy = min(user.collections_visibility, collection.privacy)`.
> - Além do teto global, apenas coleções com `show_on_profile = true` (e `privacy != 'unlisted'`) aparecem na vitrine do perfil `GET /api/v1/users/{username}/collections`.
> - O dono autenticado sempre visualiza suas próprias coleções (inclusive `private`).

### 8.1. `GET /api/v1/collections`
Lista coleções acessíveis ao usuário (com `mine=true` para gerenciar as próprias), respeitando o Teto Global de cada dono e incluindo contagem de clipes visíveis, `cover_thumbnail_url` e até 4 thumbnails de preview.
- **Auth:** Opcional (obrigatório quando `mine=true`)
- **Query Params:** `mine` (default `false`), `author` (opcional), `q` (opcional — busca case-insensitive por título da coleção), `page`, `page_size`
- **Response `200 OK`:** Envelope paginado de `CollectionSummaryResponse`.

### 8.2. `POST /api/v1/collections`
Cria uma nova coleção (playlist) de clipes. Aceita `title` (ou alias `name`), `description`, `privacy` (`public`, `friends` ou `private`; `unlisted` mantido apenas para compatibilidade legada), `show_on_profile` (`boolean`, padrão `false`) e `accent_color` (`#RRGGBB` opcional). Cada usuário pode possuir no máximo **20 coleções**.
- **Auth:** Bearer JWT obrigatório (`is_email_verified = true`)
- **Erros:** `409 COLLECTION_LIMIT_REACHED` (quando o usuário já possui 20 coleções), `403 EMAIL_NOT_VERIFIED`, `422 VALIDATION_ERROR`.
- **Request Body:**
```json
{
  "title": "Melhores Clutches de CS2",
  "description": "Compilado de rounds 1vX.",
  "privacy": "public",
  "show_on_profile": true,
  "accent_color": "#2EB886"
}
```
- **Response `201 Created`:**
```json
{
  "id": "c3d4e5f6-1111-2222-3333-444455556666",
  "title": "Melhores Clutches de CS2",
  "name": "Melhores Clutches de CS2",
  "description": "Compilado de rounds 1vX.",
  "privacy": "public",
  "effective_privacy": "public",
  "show_on_profile": true,
  "accent_color": "#2EB886",
  "clips_count": 0,
  "cover_thumbnail_url": null,
  "preview_thumbnails": [],
  "owner": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "display_name": "FalleN"
  },
  "created_at": "2026-11-21T22:10:00Z",
  "updated_at": "2026-11-21T22:10:00Z"
}
```

### 8.3. `GET /api/v1/users/{username}/collections`
Retorna a vitrine paginada de coleções de um usuário no perfil `/u/[username]` marcadas com `show_on_profile = true` (nunca lista registros legados `unlisted`), filtradas pela regra do **Teto Global** (`effective_privacy = min(owner.collections_visibility, collection.privacy)`) conforme o `current_user`:
- **Visitante anônimo ou usuário logado não-amigo:** vê apenas coleções com `effective_privacy = 'public'`.
- **Amigo aceito (`friendships.status = 'accepted'`):** vê coleções com `effective_privacy IN ('public', 'friends')`.
- **Dono do perfil autenticado:** vê todas as suas coleções marcadas com `show_on_profile = true` (incluindo `private`).
- **Teto Global `private`:** quando `owner.collections_visibility = 'private'` e o solicitante não for o dono, retorna lista vazia (`items: []`, `total: 0`) de forma segura.
- **Auth:** Opcional
- **Query Params:** `page` (default `1`), `page_size` (default `20`, máx `50`)
- **Response `200 OK`:** Envelope paginado de `CollectionSummaryResponse`:
```json
{
  "items": [
    {
      "id": "c3d4e5f6-1111-2222-3333-444455556666",
      "title": "Melhores Clutches de CS2",
      "name": "Melhores Clutches de CS2",
      "description": "Compilado de rounds 1vX.",
      "privacy": "public",
      "effective_privacy": "friends",
      "show_on_profile": true,
      "accent_color": "#2EB886",
      "clips_count": 4,
      "cover_thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
      "preview_thumbnails": [
        "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp"
      ],
      "owner": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fallen_br",
        "display_name": "FalleN",
        "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
        "discord_linked": true,
        "discord_username": "fallen_disc"
      },
      "created_at": "2026-11-21T22:10:00Z",
      "updated_at": "2026-11-21T22:12:00Z"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```
> Nota: `clips_count` contabiliza apenas clipes `status = 'ready'` visíveis ao solicitante, e `cover_thumbnail_url` corresponde à thumbnail do primeiro clipe visível (ordenado por `position ASC, added_at ASC`), ambos carregados em lote sem consultas N+1.
- **Erros:** `404 RESOURCE_NOT_FOUND` (usuário inexistente ou inativo).

### 8.4. `GET /api/v1/collections/{collection_id}`
Retorna os metadados da coleção e a lista paginada e ordenada de clipes `status = 'ready'` visíveis para o solicitante, aplicando a regra de acesso combinada (`effective_privacy`):
- `private` (individual ou via Teto Global): retorna `403 FORBIDDEN` para qualquer solicitante que não seja o dono.
- `friends` (individual ou via Teto Global): exige dono ou amizade aceita (`friendships.status = 'accepted'`). Anônimos recebem `401 INVALID_TOKEN`; usuários logados não-amigos recebem `403 FORBIDDEN` (`"Este conteúdo é visível apenas para amigos."`).
- `public`: acessível a todos.
- **Auth:** Opcional
- **Query Params:** `page` (default `1`), `page_size` (default `20`, máx `50`)
- **Response `200 OK`:**
```json
{
  "id": "c3d4e5f6-1111-2222-3333-444455556666",
  "title": "Melhores Clutches de CS2",
  "name": "Melhores Clutches de CS2",
  "description": "Compilado de rounds 1vX.",
  "privacy": "public",
  "effective_privacy": "public",
  "show_on_profile": true,
  "accent_color": "#2EB886",
  "clips_count": 1,
  "owner": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "display_name": "FalleN"
  },
  "clips": [
    {
      "position": 0,
      "added_at": "2026-11-21T22:12:00Z",
      "clip": {
        "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
        "slug": "xK9mP2qR7zA",
        "title": "Clutch 1v4 de AWP na Mirage",
        "video_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../video.mp4",
        "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
        "file_size_bytes": null,
        "duration_seconds": 34.5,
        "technical_metadata": null,
        "views_count": 129,
        "likes_count": 25,
        "is_liked": true,
        "is_favorited": false,
        "is_liked_by_me": true,
        "is_favorited_by_me": false
      }
    }
  ],
  "page": 1,
  "page_size": 20,
  "total_pages": 1,
  "created_at": "2026-11-21T22:10:00Z",
  "updated_at": "2026-11-21T22:12:00Z"
}
```
> **Restrição de Privacidade de Metadados Técnicos:** Assim como nos demais endpoints de clipes, `file_size_bytes` e `technical_metadata` em `clips[].clip` são preenchidos apenas para o proprietário de cada clipe e retornados como `null` para terceiros e visitantes anônimos.

### 8.5. `PATCH /api/v1/collections/{collection_id}`
Atualiza título (`title`/`name`), descrição, cor de destaque (`accent_color`), privacidade (`public`, `friends` ou `private`) ou exibição na vitrine do perfil (`show_on_profile`).
- **Auth:** Bearer JWT obrigatório (apenas o dono da coleção)
- **Request Body:** `{ "title": "...", "description": "...", "privacy": "private", "show_on_profile": true, "accent_color": "#E8B04B" }`
- **Response `200 OK`:** `CollectionSummaryResponse` atualizado.

### 8.6. `DELETE /api/v1/collections/{collection_id}`
Exclui a coleção (não exclui os clipes originais, apenas os vínculos em `collection_clips`).
- **Auth:** Bearer JWT obrigatório (apenas o dono da coleção)
- **Response `204 No Content`**

### 8.7. `POST /api/v1/collections/{collection_id}/clips`
Adiciona um clipe (`status = 'ready'`) a uma coleção do usuário de forma idempotente.
- **Auth:** Bearer JWT obrigatório (apenas o dono da coleção)
- **Request Body:**
```json
{
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "position": 0
}
```
- **Response `201 Created`:**
```json
{
  "collection_id": "c3d4e5f6-1111-2222-3333-444455556666",
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "position": 0,
  "added_at": "2026-11-21T22:12:00Z"
}
```

### 8.8. `DELETE /api/v1/collections/{collection_id}/clips/{clip_id}`
Remove um clipe específico da coleção (idempotente).
- **Auth:** Bearer JWT obrigatório (apenas o dono da coleção)
- **Response `204 No Content`**

---

## 9. Endpoints — Analytics do Criador (`/api/v1/analytics`)

Todas as rotas abaixo são **100% autenticadas** e restritas exclusivamente aos clipes pertencentes ao `current_user`. Todas aceitam o query param `period` (`7d` | `30d` | `90d` | `all`, padrão `30d`).

### 9.1. `GET /api/v1/analytics/overview`
Retorna os KPIs consolidados do criador, série diária contínua (`views_by_day` preenchendo dias sem atividade com `0`), resumo agrupado por jogo (`by_game`) e o top 5 de clipes (`top_clips`) no período.
- **Auth:** Bearer JWT obrigatório
- **Query Params:** `period` (`7d` | `30d` | `90d` | `all`, default: `30d`)
- **Response `200 OK` (`AnalyticsOverviewResponse`):**
```json
{
  "period": "30d",
  "total_clips": 12,
  "total_views": 1840,
  "total_likes": 310,
  "total_favorites": 74,
  "total_watch_time_seconds": 14250,
  "avg_retention_pct": 74.2,
  "completion_rate_pct": 58.5,
  "total_sessions": 410,
  "views_by_day": [
    {
      "date": "2026-11-21",
      "sessions": 0,
      "watch_time_seconds": 0
    },
    {
      "date": "2026-11-22",
      "sessions": 24,
      "watch_time_seconds": 612
    }
  ],
  "by_game": [
    {
      "game_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
      "game_name": "CS2",
      "clips_count": 8,
      "total_views": 1420,
      "avg_retention_pct": 76.4
    }
  ],
  "top_clips": [
    {
      "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "slug": "xK9mP2qR7zA",
      "title": "Clutch 1v4 de AWP na Mirage",
      "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
      "game_name": "CS2",
      "views_count": 480,
      "likes_count": 92,
      "avg_retention_pct": 81.5,
      "completion_rate_pct": 68.0
    }
  ]
}
```

---

### 9.2. `GET /api/v1/analytics/clips`
Lista paginada de **todos os clipes prontos do criador** (`public`, `friends` e `unlisted`), enriquecidos com métricas de engajamento e retenção do período sem consultas N+1.
- **Auth:** Bearer JWT obrigatório
- **Query Params:**
  - `q` (opcional): busca textual por título
  - `privacy` (opcional): `public` | `friends` | `unlisted`
  - `game_id` (opcional): UUID do jogo
  - `period` (`7d` | `30d` | `90d` | `all`, default: `30d`)
  - `sort` (`views` | `retention` | `likes` | `recent`, default: `recent`)
  - `page` (default: `1`), `page_size` (default: `20`, máx: `50`)
- **Response `200 OK` (`PaginatedResponse[CreatorClipAnalyticsItem]`):**
```json
{
  "items": [
    {
      "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "slug": "xK9mP2qR7zA",
      "title": "Clutch 1v4 de AWP na Mirage",
      "privacy": "public",
      "status": "ready",
      "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
      "duration_seconds": 34.5,
      "game_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
      "game_name": "CS2",
      "views_count": 480,
      "likes_count": 92,
      "favorites_count": 21,
      "sessions_count": 120,
      "avg_retention_pct": 81.5,
      "completion_rate_pct": 68.0,
      "created_at": "2026-11-21T22:05:00Z"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```

---

### 9.3. `GET /api/v1/analytics/clips/{clip_id}/retention`
Retorna a curva de retenção completa de 11 pontos (`0%` a `100%`), o ponto de maior queda entre faixas consecutivas (`biggest_drop_bucket_pct`) e a série diária de sessões do clipe. Retorna `403 FORBIDDEN` caso o clipe pertença a outro usuário.
- **Auth:** Bearer JWT obrigatório (somente dono do clipe)
- **Query Params:** `period` (`7d` | `30d` | `90d` | `all`, default: `30d`)
- **Response `200 OK` (`ClipRetentionResponse`):**
```json
{
  "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "slug": "xK9mP2qR7zA",
  "title": "Clutch 1v4 de AWP na Mirage",
  "duration_seconds": 34.5,
  "period": "30d",
  "total_sessions": 40,
  "avg_watch_seconds": 24.8,
  "avg_retention_pct": 72.5,
  "completion_rate_pct": 55.0,
  "biggest_drop_bucket_pct": 30,
  "views_by_day": [
    {
      "date": "2026-11-22",
      "sessions": 12,
      "watch_time_seconds": 298
    }
  ],
  "curve": [
    { "bucket_pct": 0, "retention_pct": 100.0, "sessions": 40 },
    { "bucket_pct": 10, "retention_pct": 95.0, "sessions": 38 },
    { "bucket_pct": 20, "retention_pct": 90.0, "sessions": 36 },
    { "bucket_pct": 30, "retention_pct": 65.0, "sessions": 26 },
    { "bucket_pct": 40, "retention_pct": 62.5, "sessions": 25 },
    { "bucket_pct": 50, "retention_pct": 60.0, "sessions": 24 },
    { "bucket_pct": 60, "retention_pct": 57.5, "sessions": 23 },
    { "bucket_pct": 70, "retention_pct": 55.0, "sessions": 22 },
    { "bucket_pct": 80, "retention_pct": 55.0, "sessions": 22 },
    { "bucket_pct": 90, "retention_pct": 55.0, "sessions": 22 },
    { "bucket_pct": 100, "retention_pct": 50.0, "sessions": 20 }
  ]
}
```
> Quando `total_sessions == 0`, os 11 pontos de `curve` são retornados com `retention_pct: 0.0` e `sessions: 0`, e `biggest_drop_bucket_pct` é `null`.

---

## 10. Endpoints — Amizades (`/api/v1/friends`)

### 10.1. `GET /api/v1/friends`
Lista paginada dos amigos aceitos (`status = 'accepted'`) do usuário autenticado.
- **Auth:** Bearer JWT obrigatório
- **Query Params:** `page` (default `1`), `page_size` (default `20`, máx `50`)
- **Response `200 OK`:** Envelope paginado de `FriendItemResponse`:
```json
{
  "items": [
    {
      "friendship_id": "a1b2c3d4-1111-2222-3333-444455556666",
      "since": "2026-11-27T15:00:00Z",
      "user": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fer_br",
        "display_name": "Fernando Alvarenga",
        "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
        "discord_linked": true,
        "discord_username": "fer_god"
      }
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```

### 10.2. `GET /api/v1/friends/requests`
Lista todos os pedidos de amizade pendentes do usuário autenticado, separados em `received` (recebidos) e `sent` (enviados).
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK` (`FriendRequestsResponse`):**
```json
{
  "received": [
    {
      "friendship_id": "a1b2c3d4-1111-2222-3333-444455556666",
      "direction": "received",
      "created_at": "2026-11-27T14:55:00Z",
      "user": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fer_br",
        "display_name": "Fernando Alvarenga",
        "avatar_url": null,
        "discord_linked": false,
        "discord_username": null
      }
    }
  ],
  "sent": []
}
```

### 10.3. `POST /api/v1/friends/request/{user_id}`
Envia um pedido de amizade para `{user_id}` e cria notificação `friend_request` para o destinatário. Caso o destinatário já tenha enviado um pedido pendente para o usuário autenticado, aceita automaticamente (`status = "accepted"`, `auto_accepted = true`), marca a notificação original como lida e cria notificação `friend_accepted`.
- **Auth:** Bearer JWT obrigatório
- **Response `201 Created` (`FriendshipActionResponse`):**
```json
{
  "friendship_id": "a1b2c3d4-1111-2222-3333-444455556666",
  "status": "pending",
  "auto_accepted": false,
  "message": "Pedido de amizade enviado com sucesso.",
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fer_br",
    "display_name": "Fernando Alvarenga",
    "avatar_url": null,
    "discord_linked": false,
    "discord_username": null
  }
}
```
- **Erros:** `400 BAD_REQUEST` (auto-pedido), `404 RESOURCE_NOT_FOUND` (usuário inexistente/inativo), `409 CONFLICT` (já são amigos ou pedido já enviado).

### 10.4. `POST /api/v1/friends/{friendship_id}/accept`
Aceita um pedido de amizade pendente (permitido apenas ao `addressee`), marca a notificação original `friend_request` como lida e cria notificação `friend_accepted` para o `requester`.
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK` (`FriendshipActionResponse`):** `status: "accepted"`, `message: "Pedido de amizade aceito com sucesso."`.
- **Erros:** `403 FORBIDDEN` (não é o destinatário), `404 RESOURCE_NOT_FOUND`, `409 CONFLICT` (já aceito).

### 10.5. `DELETE /api/v1/friends/{friendship_id}`
Recusa pedido recebido, cancela pedido enviado ou desfaz amizade existente (permitido apenas ao `requester` ou `addressee`). Marca eventuais notificações `friend_request` vinculadas como lidas.
- **Auth:** Bearer JWT obrigatório
- **Response `204 No Content`**
- **Erros:** `403 FORBIDDEN`, `404 RESOURCE_NOT_FOUND`.

---

## 11. Endpoints — Notificações (`/api/v1/notifications`)

### 11.1. `GET /api/v1/notifications`
Lista paginada das notificações do usuário autenticado ordenadas da mais recente para a mais antiga, com dados do `actor` e contador global `unread_count`.
- **Auth:** Bearer JWT obrigatório
- **Query Params:** `unread_only` (opcional, default `false`), `page` (default `1`), `page_size` (default `20`, máx `50`)
- **Response `200 OK` (`NotificationListResponse`):**
```json
{
  "items": [
    {
      "id": "b2c3d4e5-1111-2222-3333-444455556666",
      "type": "friend_request",
      "entity_id": "a1b2c3d4-1111-2222-3333-444455556666",
      "is_read": false,
      "created_at": "2026-11-27T14:55:00Z",
      "actor": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fallen_br",
        "display_name": "FalleN",
        "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp"
      }
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1,
  "unread_count": 1
}
```

### 11.2. `PATCH /api/v1/notifications/{notification_id}/read`
Marca uma notificação específica do usuário autenticado como lida (`is_read = true`).
- **Auth:** Bearer JWT obrigatório (somente destinatário)
- **Response `200 OK`:** Objeto `NotificationItemResponse` atualizado.
- **Erros:** `403 FORBIDDEN`, `404 RESOURCE_NOT_FOUND`.

### 11.3. `POST /api/v1/notifications/read-all`
Marca todas as notificações não lidas do usuário autenticado como lidas em uma única operação.
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK` (`MarkAllNotificationsReadResponse`):**
```json
{
  "updated_count": 3,
  "message": "Todas as notificações foram marcadas como lidas."
}
```

---

## 12. Endpoints — Links de Convite (`/api/v1/invites`)

### 12.1. `GET /api/v1/invites/me`
Retorna o código pessoal de convite (`invite_code`) e a URL completa compartilhável (`{FRONTEND_URL}/invite/{invite_code}`).
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK` (`MyInviteResponse`):**
```json
{
  "invite_code": "xK9mP2qR7zAb",
  "invite_url": "https://clipai.com.br/invite/xK9mP2qR7zAb"
}
```

### 12.2. `GET /api/v1/invites/{code}`
Retorna um preview público seguro de quem está convidando (sem e-mail ou dados sensíveis).
- **Auth:** Público
- **Response `200 OK` (`InvitePreviewResponse`):**
```json
{
  "invite_code": "xK9mP2qR7zAb",
  "username": "fallen_br",
  "display_name": "FalleN",
  "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
  "discord_username": "fallen_disc"
}
```
- **Erros:** `404 RESOURCE_NOT_FOUND` (código inválido ou usuário inativo).

### 12.3. `POST /api/v1/invites/{code}/accept`
Aceita um link de convite e estabelece diretamente amizade com `status = "accepted"` entre o dono do convite e o usuário autenticado (ou atualiza pedido pendente existente para `accepted`), criando notificação `friend_accepted` para quem convidou. Idempotente caso já sejam amigos (`already_friends: true`).
- **Auth:** Bearer JWT obrigatório
- **Response `200 OK` (`InviteAcceptResponse`):**
```json
{
  "friendship_id": "a1b2c3d4-1111-2222-3333-444455556666",
  "status": "accepted",
  "already_friends": false,
  "message": "Convite aceito! Vocês agora são amigos.",
  "inviter": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "display_name": "FalleN",
    "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
    "discord_linked": true,
    "discord_username": "fallen_disc"
  }
}
```
- **Erros:** `400 BAD_REQUEST` (auto-convite), `404 RESOURCE_NOT_FOUND` (código inválido ou usuário inativo).

---

## 13. Endpoints — Painel Administrativo e Moderação (`/api/v1/admin`)

Todas as rotas sob `/api/v1/admin` exigem autenticação Bearer JWT com `is_active = true` e `is_admin = true` (`Depends(get_admin_user)`). Usuários autenticados sem permissão administrativa recebem HTTP `403 FORBIDDEN` (`"Acesso restrito a administradores."`).

Além disso, todas as rotas administrativas **exceto** `POST /api/v1/admin/step-up` e `POST /api/v1/admin/step-up/refresh` são protegidas por verificação 2FA *step-up* (`Depends(require_admin_step_up)`), exigindo o cabeçalho `X-Admin-Step-Up: <step_up_token>` (JWT assinado com `purpose = "admin_step_up"`, `sub = str(user.id)` e TTL estrito de **30 segundos**). Quando o cabeçalho estiver ausente, inválido, expirado ou pertencer a outro usuário, a API responde com HTTP `403 ADMIN_STEP_UP_REQUIRED` (`"Verificação 2FA obrigatória ou sessão administrativa expirada."`).

> **Nota sobre CORS:** O cabeçalho `X-Admin-Step-Up` está explicitamente liberado em `allow_headers` no `CORSMiddleware` para permitir requisições *preflight* (`OPTIONS`) do `clipai-web`.

### 13.0.1. `POST /api/v1/admin/step-up`
Valida um código TOTP de 6 dígitos (PyOTP) da conta administrativa autenticada e emite um JWT *step-up* válido por **30 segundos** para uso no cabeçalho `X-Admin-Step-Up`.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`); isento de `X-Admin-Step-Up`
- **Request Body:**
```json
{
  "code": "123456"
}
```
- **Response `200 OK` (`AdminStepUpResponse` — `camelCase`):**
```json
{
  "stepUpToken": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "expiresInSeconds": 30,
  "expiresAt": "2026-12-09T17:26:05Z"
}
```
- **Erros:**
  - `401 INVALID_TOKEN` (usuário não autenticado)
  - `403 FORBIDDEN` (`"Acesso restrito a administradores."`)
  - `403 ADMIN_2FA_NOT_ENABLED` (`"Ative o 2FA na sua conta antes de aceder ao painel administrativo."`)
  - `403 INVALID_ADMIN_2FA_CODE` (`"Código 2FA inválido ou expirado."`)
  - `422 VALIDATION_ERROR` (`code` fora do formato numérico de 6 dígitos)

---

### 13.0.2. `POST /api/v1/admin/step-up/refresh`
Valida o JWT atual enviado no cabeçalho `X-Admin-Step-Up` (assinatura, `purpose == "admin_step_up"`, `sub == str(user.id)` e `exp > now`) e emite um novo `stepUpToken` renovado por mais **30 segundos**.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`; isento de `require_admin_step_up`
- **Request Body:** Nenhum
- **Response `200 OK` (`AdminStepUpResponse` — `camelCase`):**
```json
{
  "stepUpToken": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
  "expiresInSeconds": 30,
  "expiresAt": "2026-12-09T17:26:35Z"
}
```
- **Erros:**
  - `401 INVALID_TOKEN` (usuário não autenticado)
  - `403 FORBIDDEN` (`"Acesso restrito a administradores."`)
  - `403 ADMIN_STEP_UP_REQUIRED` (`"Sessão administrativa expirada."`)

---

### 13.1. `GET /api/v1/admin/overview`
Retorna KPIs consolidados da plataforma em tempo real para o dashboard administrativo.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Response `200 OK` (`AdminOverviewResponse`):**
```json
{
  "users": {
    "total": 1240,
    "active": 1228,
    "suspended": 12,
    "verified": 1150,
    "with_2fa": 184,
    "with_discord": 642,
    "new_last_24h": 18
  },
  "clips": {
    "total": 4820,
    "ready": 4760,
    "pending_upload": 14,
    "failed": 46,
    "new_last_24h": 95,
    "total_storage_bytes": 98765432100
  },
  "moderation": {
    "pending_reports_count": 7
  },
  "system": {
    "api_status": "ok",
    "database": "connected"
  }
}
```

---

### 13.2. `GET /api/v1/admin/analytics`
Retorna métricas globais da plataforma no período selecionado, série diária contínua, ranking por jogo e top 10 criadores.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Query Params:** `period` (`7d` | `30d` | `90d` | `all`, default: `30d`)
- **Response `200 OK` (`AdminAnalyticsResponse`):**
```json
{
  "period": "30d",
  "summary": {
    "new_users": 210,
    "new_clips": 680,
    "total_views": 45200,
    "total_likes": 6340,
    "total_favorites": 1490,
    "avg_retention_pct": 71.4,
    "completion_rate_pct": 54.8
  },
  "daily_series": [
    {
      "date": "2026-12-02",
      "new_users": 8,
      "new_clips": 24,
      "views": 1420
    }
  ],
  "by_game": [
    {
      "game_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
      "game_name": "CS2",
      "clips_count": 320,
      "total_views": 21400,
      "avg_retention_pct": 74.2
    }
  ],
  "top_creators": [
    {
      "user_id": "550e8400-e29b-41d4-a716-446655440000",
      "username": "fallen_br",
      "display_name": "FalleN",
      "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
      "clips_count": 18,
      "total_views": 4820,
      "total_likes": 612
    }
  ]
}
```

---

### 13.3. `GET /api/v1/admin/reports`
Lista paginada da fila de denúncias com snapshots preservados, dados atuais do clipe (quando ainda existir), denunciante e revisor.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Query Params:**
  - `status` (`pending` | `resolved` | `dismissed` | `all`, default: `pending`)
  - `page` (default: `1`), `page_size` (default: `20`, máx: `50`)
- **Response `200 OK` (`PaginatedResponse[AdminReportItemResponse]`):**
```json
{
  "items": [
    {
      "id": "d4e5f6a7-1111-2222-3333-444455556666",
      "clip_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "clip_title_snapshot": "Clutch 1v4 de AWP na Mirage",
      "clip_slug_snapshot": "xK9mP2qR7zA",
      "reason": "inappropriate_content",
      "description": "Conteúdo ofensivo no áudio do clipe.",
      "status": "pending",
      "resolution_note": null,
      "resolved_at": null,
      "created_at": "2026-12-03T15:30:00Z",
      "updated_at": "2026-12-03T15:30:00Z",
      "clip": {
        "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
        "slug": "xK9mP2qR7zA",
        "title": "Clutch 1v4 de AWP na Mirage",
        "video_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../video.mp4",
        "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
        "privacy": "public",
        "author": {
          "id": "550e8400-e29b-41d4-a716-446655440000",
          "username": "fallen_br",
          "display_name": "FalleN",
          "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp"
        }
      },
      "reporter": {
        "id": "660e8400-e29b-41d4-a716-446655440111",
        "username": "fer_br",
        "display_name": "fer",
        "avatar_url": null
      },
      "reviewed_by": null
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```

---

### 13.4. `PATCH /api/v1/admin/reports/{report_id}`
Julga uma denúncia pendente aplicando a ação de moderação solicitada.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Request Body:**
```json
{
  "action": "resolve_hide_clip",
  "resolution_note": "Clipe movido para não listado por violar diretrizes de áudio."
}
```
> Valores aceitos em `action`:
> - `"dismiss"`: marca apenas esta denúncia como `dismissed`.
> - `"resolve_hide_clip"`: altera `clip.privacy = "unlisted"` (se existir) e marca esta e demais denúncias `pending` do mesmo clipe como `resolved`.
> - `"resolve_delete_clip"`: marca esta e demais denúncias `pending` do mesmo clipe como `resolved`, exclui o clipe do banco e remove vídeo e thumbnail do Cloudflare R2.
- **Response `200 OK`:** `AdminReportItemResponse` atualizado.
- **Erros:** `400 BAD_REQUEST` (denúncia já analisada), `403 FORBIDDEN`, `403 ADMIN_STEP_UP_REQUIRED`, `404 RESOURCE_NOT_FOUND`.

---

### 13.5. `GET /api/v1/admin/clips`
Lista paginada global de clipes (todos os status e privacidades) com contagem de denúncias pendentes.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Query Params:** `q` (opcional), `privacy` (`public` | `friends` | `unlisted`), `status` (`pending_upload` | `ready` | `failed`), `page`, `page_size`
- **Response `200 OK` (`PaginatedResponse[AdminClipItemResponse]`):**
```json
{
  "items": [
    {
      "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "slug": "xK9mP2qR7zA",
      "title": "Clutch 1v4 de AWP na Mirage",
      "status": "ready",
      "privacy": "public",
      "video_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../video.mp4",
      "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
      "file_size_bytes": 48234496,
      "duration_seconds": 34.5,
      "views_count": 128,
      "likes_count": 24,
      "favorites_count": 7,
      "pending_reports_count": 2,
      "author": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fallen_br",
        "display_name": "FalleN",
        "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp"
      },
      "game": {
        "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
        "name": "CS2",
        "slug": "cs2"
      },
      "created_at": "2026-11-21T22:05:00Z",
      "updated_at": "2026-11-21T22:06:10Z"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```

---

### 13.6. `PATCH /api/v1/admin/clips/{clip_id}/privacy`
Altera forçadamente a privacidade de qualquer clipe pela moderação.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Request Body:**
```json
{
  "privacy": "unlisted"
}
```
- **Response `200 OK`:** `AdminClipItemResponse` atualizado.
- **Erros:** `403 FORBIDDEN`, `403 ADMIN_STEP_UP_REQUIRED`, `404 RESOURCE_NOT_FOUND`.

---

### 13.7. `DELETE /api/v1/admin/clips/{clip_id}`
Exclui definitivamente o clipe do banco de dados, marca denúncias pendentes associadas como `resolved` e remove os arquivos de vídeo e thumbnail do Cloudflare R2.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Response `204 No Content`**
- **Erros:** `403 FORBIDDEN`, `403 ADMIN_STEP_UP_REQUIRED`, `404 RESOURCE_NOT_FOUND`.

---

### 13.8. `GET /api/v1/admin/users`
Lista paginada global de contas de usuários com busca case-insensitive por `username`, `display_name` ou `email` (com escape de caracteres curinga `%`, `_` e `\`), filtro por `is_active` e contagens de clipes e denúncias. Retorna apenas campos seguros (nunca expõe `password_hash`, segredos TOTP ou tokens).
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Query Params:** `q` (opcional, máx. 120 chars), `is_active` (`boolean`, opcional), `page` (padrão `1`, `>= 1`), `page_size` (padrão `20`, `1..100`)
- **Erros:** `401 INVALID_TOKEN`, `403 FORBIDDEN`, `403 ADMIN_STEP_UP_REQUIRED`, `422 VALIDATION_ERROR`.
- **Response `200 OK` (`PaginatedResponse[AdminUserItemResponse]`):**
```json
{
  "items": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "username": "fallen_br",
      "email": "gabriel@exemplo.com.br",
      "display_name": "FalleN",
      "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
      "is_active": true,
      "is_email_verified": true,
      "is_2fa_enabled": true,
      "is_admin": false,
      "discord_linked": true,
      "discord_username": "fallen_disc",
      "clips_count": 12,
      "reports_count": 1,
      "created_at": "2026-11-21T22:00:00Z"
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```

---

### 13.9. `PATCH /api/v1/admin/users/{user_id}/status`
Suspende (`is_active: false`) ou reativa (`is_active: true`) uma conta de usuário. Ao suspender, revoga imediatamente todos os `refresh_tokens` ativos desse usuário. Impede auto-suspensão (`400 BAD_REQUEST`) e suspensão de outro administrador (`403 FORBIDDEN`).
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Request Body:**
```json
{
  "is_active": false
}
```
- **Response `200 OK`:** `AdminUserItemResponse` atualizado.
- **Erros:** `400 BAD_REQUEST` (auto-suspensão), `403 FORBIDDEN` (tentativa de suspender outro admin), `403 ADMIN_STEP_UP_REQUIRED`, `404 RESOURCE_NOT_FOUND`.

---

### 13.10. `GET /api/v1/admin/users/{user_id}/metrics`
Retorna métricas de perfil e contadores de denúncias de um usuário calculados sob demanda diretamente no banco via queries SQL agregadas (sem N+1). Retorna `0` para contagens vazias e `null` para datas inexistentes.
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Response `200 OK` (`AdminUserMetricsResponse`):**
```json
{
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "display_name": "FalleN",
    "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
    "is_admin": false,
    "is_active": true,
    "created_at": "2026-11-21T22:00:00Z"
  },
  "clips_count": 2,
  "total_views": 230,
  "avg_views_per_clip": 115.0,
  "total_likes_received": 24,
  "total_favorites_received": 6,
  "collections_count": 1,
  "storage_bytes": 16000000,
  "total_duration_seconds": 50.0,
  "last_clip_at": "2026-12-18T12:00:00Z",
  "reports_made_count": 1,
  "reports_received_count": 3,
  "reports_received_pending_count": 2
}
```
> **Nota de schema:** o modelo `users` utiliza `is_admin` (não possui coluna `role`) e não armazena `last_login_at`.
- **Erros:** `401 INVALID_TOKEN`, `403 FORBIDDEN`, `403 ADMIN_STEP_UP_REQUIRED`, `404 RESOURCE_NOT_FOUND`.

---

### 13.11. `GET /api/v1/admin/users/{user_id}/reports`
Lista paginada de denúncias feitas (`direction=made`) ou recebidas em clipes de autoria do usuário (`direction=received`), ordenadas por `created_at DESC` com eager loading (sem N+1).
- **Auth:** Bearer JWT obrigatório (`is_admin = true`) + Header `X-Admin-Step-Up`
- **Query Params:**
  - `direction` (**obrigatório**): `"made"` ou `"received"`
  - `page` (opcional, padrão `1`, `>= 1`)
  - `page_size` (opcional, padrão `20`, `1..50`)
  - `status` (opcional): `"pending"`, `"resolved"` ou `"dismissed"`
- **Response `200 OK` (`PaginatedResponse[AdminUserReportItemResponse]`):**
```json
{
  "items": [
    {
      "id": "d4e5f6a7-1111-2222-3333-444455556666",
      "direction": "received",
      "reason": "hate_speech",
      "description": "Conteúdo ofensivo no áudio.",
      "status": "pending",
      "target_type": "clip",
      "target_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "target_title": "Ace Mirage",
      "counterpart": {
        "id": "660e8400-e29b-41d4-a716-446655440001",
        "username": "fer_br",
        "avatar_url": null
      },
      "created_at": "2026-12-18T14:00:00Z",
      "resolved_at": null
    }
  ],
  "page": 1,
  "page_size": 20,
  "total": 1,
  "total_pages": 1
}
```
> Em `direction="received"`, `counterpart` representa o denunciante; em `direction="made"`, representa o autor do clipe (pode ser `null` se o clipe já tiver sido excluído).
- **Erros:** `401 INVALID_TOKEN`, `403 FORBIDDEN`, `403 ADMIN_STEP_UP_REQUIRED`, `404 RESOURCE_NOT_FOUND`, `422 VALIDATION_ERROR`.

---

## 14. Endpoints — Integração Bot Discord (`/api/v1/bot`)

Rotas de serviço protegidas exclusivamente pelo header `X-Bot-Api-Key` validado contra a variável de ambiente `BOT_API_KEY` (em tempo constante via `secrets.compare_digest`).

### 14.1. `GET /api/v1/bot/users/{discord_id}/recent-views`
Busca a conta ativa vinculada ao `discord_id` informado e retorna os últimos clipes distintos (`status = 'ready'`, visíveis ao usuário) assistidos por ele em `clip_watch_sessions`, ordenados pela sessão mais recente (`MAX(updated_at) DESC`).
- **Auth:** Header `X-Bot-Api-Key` obrigatório
- **Query Params:**
  - `limit` (opcional, `1..10`, default `10`): Quantidade máxima de clipes distintos retornados
- **Response `200 OK` (`BotRecentViewsResponse`):**
```json
{
  "discord_id": "112233445566778899",
  "user": {
    "id": "550e8400-e29b-41d4-a716-446655440000",
    "username": "fallen_br",
    "display_name": "FalleN",
    "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
    "discord_username": "fallen_disc"
  },
  "items": [
    {
      "id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
      "slug": "xK9mP2qR7zA",
      "title": "Clutch 1v4 de AWP na Mirage",
      "privacy": "public",
      "video_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../video.mp4",
      "thumbnail_url": "https://cdn.clipai.com.br/clips/550e.../9b1d.../thumb.webp",
      "duration_seconds": 34.5,
      "views_count": 128,
      "likes_count": 24,
      "favorites_count": 7,
      "author": {
        "id": "550e8400-e29b-41d4-a716-446655440000",
        "username": "fallen_br",
        "display_name": "FalleN",
        "avatar_url": "https://cdn.clipai.com.br/avatars/550e8400.webp",
        "discord_linked": true,
        "discord_username": "fallen_disc",
        "is_2fa_enabled": false,
        "has_password": true
      },
      "game": {
        "id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
        "name": "CS2",
        "slug": "cs2"
      },
      "tags": ["clutch", "awp"],
      "created_at": "2026-11-21T22:05:00Z",
      "watched_at": "2026-12-07T14:50:00Z"
    }
  ],
  "total": 1
}
```
- **Erros:** `401 INVALID_TOKEN` (header ausente ou inválido), `403 FORBIDDEN` (`BOT_API_KEY` não configurada no ambiente), `404 RESOURCE_NOT_FOUND` (`"Nenhuma conta CLIPAÍ vinculada a este usuário do Discord foi encontrada."`), `422 VALIDATION_ERROR`.
