# Guia de Qualidade de Código — SonarCloud (`clipai-api`)

Padrões práticos para manter o Quality Gate do SonarCloud verde em novos PRs.

## 1. FastAPI — Sem `response_model` Redundante (`python:S8409`)
Não repita `response_model` no decorator quando a rota já declara o tipo de retorno. Use `response_model` apenas quando o retorno real divergir do schema de saída (ex.: ORM filtrado para um schema menor).
```python
# Evitar
@router.get("/clips/{clip_id}", response_model=ClipResponse)
async def get_clip(clip_id: UUID) -> ClipResponse: ...


# Preferir
@router.get("/clips/{clip_id}")
async def get_clip(clip_id: UUID) -> ClipResponse: ...
```

## 2. FastAPI — `Annotated` para Dependências (`python:S8410`)
Use `Annotated[..., Depends(...)]` ou type aliases reutilizáveis em `app/core/dependencies.py` em vez de `Depends(...)` como valor padrão.
```python
# Evitar
async def list_clips(db: AsyncSession = Depends(get_db)) -> list[ClipResponse]: ...


# Preferir
DbSession = Annotated[AsyncSession, Depends(get_db)]


async def list_clips(db: DbSession) -> list[ClipResponse]: ...
```

## 3. Python 3.12+ Idiomático (`python:S6796`, `python:S7503`)
- Use sintaxe PEP 695 (`def fn[T](...)`) em vez de `TypeVar` em funções genéricas.
- Não marque função como `async def` sem `await` (exceto exigência de interface/framework).
```python
# Evitar
T = TypeVar("T")


async def first_item(items: list[T]) -> T:
    return items[0]


# Preferir
def first_item[T](items: list[T]) -> T:
    return items[0]
```

## 4. Manutenibilidade e Segurança (`python:S1192`, `python:S107`, `pythonbugs:S2259`)
- Extraia strings repetidas 3+ vezes (mensagens, cabeçalhos, chaves) para constantes de módulo.
- Limite parâmetros a `<= 7`; agrupe excedentes em schemas Pydantic, dataclasses ou dependências.
- Valide `None` explicitamente antes de acessar atributos/métodos em valores `X | None`.
```python
# Evitar
def build(a, b, c, d, e, f, g, h):
    return user.email


# Preferir
CLIP_NOT_FOUND_MSG = "Clipe não encontrado."


def build(payload: ClipCreateInput, user: User | None) -> str:
    if user is None:
        raise AppError(status_code=404, code="NOT_FOUND", message=CLIP_NOT_FOUND_MSG)
    return user.email
```

## 5. Higiene de Testes (`python:S9073`, `python:S5778`)
- Nunca combine condições em `assert a and b`; use múltiplos `assert` independentes.
- Mantenha apenas **uma chamada** que pode lançar exceção dentro de `with pytest.raises(...)`.
```python
# Evitar
with pytest.raises(AppError):
    payload = build_payload()
    await service.execute(payload)
assert res.status_code == 200 and res.json()["ok"] is True

# Preferir
payload = build_payload()
with pytest.raises(AppError):
    await service.execute(payload)
assert res.status_code == 200
assert res.json()["ok"] is True
```

## 6. Supressões Proibidas
Não use `# NOSONAR`, `# noqa` ou `# type: ignore` para mascarar alertas sem justificativa técnica documentada no comentário.
