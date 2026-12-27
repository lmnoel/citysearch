# CitySearch API Contract

Generated OpenAPI schema and TypeScript types shared between `backend/` and `frontend/`.

## Regenerating

1. Export the OpenAPI schema from FastAPI:

```bash
cd backend
uv run citysearch export-openapi
```

2. Generate TypeScript types:

```bash
cd api
npm install
npm run generate
```

Outputs:
- `openapi.json` — OpenAPI 3.1 spec from FastAPI/Pydantic
- `src/schema.d.ts` — generated TypeScript definitions imported by `frontend/`
