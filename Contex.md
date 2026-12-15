# Contexto de Scraping y Negocio (`Contex.md`)

> **FUENTE CANÓNICA DE CONTEXTO:** Los agentes de diseño (`source-scout`, `source-assessor`, `silver-designer`, `gate-sentinel`) consultan este documento para determinar qué buscar, qué atributos modelar y qué excluir al procesar cualquier fuente o requerimiento.

---

## 1. Propósito de Negocio

Construir un repositorio de datos confiable para **armar, evaluar y recomendar equipos competitivos de Pokémon GO (PvP / GO Battle League)** a partir de dos fuentes:

1. **Fuente externa (ranking competitivo):** `https://pvpoke.com` — listado y estadísticas de los Pokémon que participan en una **liga configurable** (ej. Super/Great League, Ultra League, Master League o copas temáticas). La liga objetivo puede cambiar periódicamente según la rotación de la temporada.
2. **Fuente interna (base de datos del usuario):** colección personal de Pokémon que posee el usuario, detallando especie, variante/forma, condición **Oscuro (Shadow)**, IVs, nivel y movimientos aprendidos — incluyendo **movimientos Legacy (Elite TM)**.

El objetivo final sobre estos datos es habilitar recomendaciones accionables tanto para:
- **Equipos con Pokémon que el usuario ya posee** (comparación exacta contra su BD, considerando legacy y oscuros).
- **Equipos que incluyan Pokémon que el usuario aún no posee**, indicando claramente dónde y cómo conseguirlos, en qué fase evolutiva buscarlos y qué IVs/nivel objetivo priorizar (ej. si el equipo requiere un Charizard: `"Charmander 0/15/13 lv 19.5"`).
- **Estrategias de combate**: composición por roles (*lead*, *safe swap*, *closer*), sinergia de **debilidades y resistencias**, y recomendaciones de cambio si el líder entra en desventaja frente al rival.

> **Nota arquitectónica (`AGENTS.md`):** la extracción y normalización desde `pvpoke.com` y la BD del usuario son **100% deterministas** (sin llamadas a LLMs en runtime). La lógica de recomendación estratégica y armado de equipos consume las tablas normalizadas.

---

## 2. Criterios de Inclusión (En-Scope: Lo que SÍ se debe ingestar)

### 2.1 Alcance y límites de ingesta
- **Límite estricto por liga:** ingestar únicamente el **Top 200** del ranking publicado en `pvpoke.com` para la liga activa configurada. **No extenderse más allá de la posición 200.**
- **Parametrización de liga:** la configuración de la ingesta debe permitir cambiar fácilmente la liga o copa objetivo (ej. `great`, `ultra`, `master`, o copa temporal) sin reescribir el pipeline.
- **Datos de la fuente externa (`pvpoke.com`):**
  - Posición en el ranking (`rank`), puntuación (`score`) y métricas PvP relevantes (`lead`, `closer`, `switch`, `charger`, `attacker`, `consistency` si están disponibles).
  - Especie, forma regional/alternativa y condición **Shadow / Oscuro** si aparece en el ranking.
  - Tipos elementales, estadísticas base y **combinación de IVs + nivel óptimo** recomendados para la liga.
  - **Movimientos recomendados** (ataque rápido y ataques cargados), identificando explícitamente si un movimiento es **Legacy / Elite TM**.
  - **Movimientos alternativos** (no legacy) recomendados cuando uno o más ataques principales son Legacy.
  - **Debilidades, resistencias**, principales victorias (*key wins*) y principales derrotas/counters (*key losses*).
  - **Habilidades o mecánicas especiales** relevantes en combate cuando apliquen (ej. escudos extra o cambios de forma como Mimikyu u otras mecánicas equivalentes documentadas).
  - Referencias de **adquisición / obtención** cuando estén disponibles o sean mapeables (pre-evolución recomendada, método de captura/obtención: salvaje, incursión, huevo, investigación, Team GO Rocket, evento, intercambio, etc.).
- **Datos de la fuente interna (BD del usuario):**
  - Inventario completo de Pokémon poseídos por el usuario.
  - Identificación exacta de especie, forma/variante, estado **Shadow / Oscuro / Purificado**.
  - IVs exactos (`atk / def / sta`), nivel actual y CP.
  - Movimientos actuales (rápido y cargados), marcando explícitamente los **movimientos Legacy** que ya posee.

### 2.2 Atributos Clave Requeridos en el Esquema / Contratos

#### A. Ranking PvPoke (por liga, máx. Top 200)

| Campo Canónico | Tipo | Descripción | Obligatorio |
| :--- | :---: | :--- | :---: |
| `league` | `string` | Identificador de la liga o copa activa (ej. `great`, `ultra`, `master`). | **Sí (PK)** |
| `id` | `string` | Identificador único y estable del Pokémon/variante en PvPoke (ej. `azumarill`, `charizard_shadow`). | **Sí (PK)** |
| `rank` | `integer` | Posición en el ranking de la liga (`1` a `200`). | **Sí** |
| `name` | `string` | Nombre de la especie y variante/forma (incluyendo si es Oscuro/Shadow). | **Sí** |
| `types` | `array` / `string` | Tipo o tipos elementales del Pokémon. | **Sí** |
| `score` | `number` | Puntuación general en el ranking de la liga. | **Sí** |
| `is_shadow` | `boolean` | Indica si la entrada corresponde a la versión Oscura (Shadow). | **Sí** |
| `recommended_ivs` | `string` | IVs óptimos recomendados para la liga (ej. `0/15/13`). | Recomendado |
| `recommended_level` | `number` | Nivel óptimo correspondiente a los IVs recomendados (ej. `19.5`). | Recomendado |
| `fast_move` | `string` | Ataque rápido recomendado. | **Sí** |
| `charged_moves` | `array` / `string` | Ataques cargados recomendados. | **Sí** |
| `legacy_moves` | `array` / `string` | Subconjunto de movimientos recomendados que son Legacy / Elite TM. | Recomendado |
| `alternative_moves` | `array` / `string` | Movimientos alternativos recomendados si no se cuenta con los Legacy. | Recomendado |
| `weaknesses` | `array` / `string` | Tipos elementales a los que es débil. | Recomendado |
| `resistances` | `array` / `string` | Tipos elementales que resiste. | Recomendado |
| `key_wins` | `array` / `string` | Principales enfrentamientos favorables (*matchups* ganados). | Recomendado |
| `key_losses` | `array` / `string` | Principales counters o enfrentamientos desfavorables. | Recomendado |
| `special_mechanics` | `string` | Habilidades o mecánicas especiales aplicables en combate (si posee). | Opcional |
| `acquisition_hint` | `string` | Pre-evolución recomendada, IVs/nivel objetivo y fuente de obtención (ej. `"Charmander 0/15/13 lv 19.5"`). | Opcional |
| `source_url` | `string` | Enlace permanente a la entrada o ranking de PvPoke. | **Sí** |

#### B. Inventario del Usuario (BD interna)

| Campo Canónico | Tipo | Descripción | Obligatorio |
| :--- | :---: | :--- | :---: |
| `user_pokemon_id` | `string` | Identificador único del ejemplar en la BD del usuario. | **Sí (PK)** |
| `species_id` | `string` | Identificador de especie/variante compatible con el `id` de PvPoke para cruce seguro. | **Sí** |
| `is_shadow` | `boolean` | Indica si el ejemplar es Oscuro (Shadow). | **Sí** |
| `iv_atk` / `iv_def` / `iv_sta` | `integer` | Valores individuales exactos (`0–15`). | **Sí** |
| `level` | `number` | Nivel actual del Pokémon (con incrementos de `0.5`). | **Sí** |
| `cp` | `integer` | Puntos de Combate actuales. | Recomendado |
| `fast_move` | `string` | Ataque rápido actual. | **Sí** |
| `charged_moves` | `array` / `string` | Ataques cargados actuales. | **Sí** |
| `legacy_moves` | `array` / `string` | Movimientos Legacy que ya posee el ejemplar. | **Sí** |

---

## 3. Criterios de Exclusión (Out-of-Scope: Lo que se DEBE IGNORAR)

- ❌ **Posiciones mayores a 200:** descartar cualquier Pokémon del ranking por debajo del Top 200 en la liga configurada.
- ❌ **Secciones no relacionadas de PvPoke:** artículos/noticias, notas de versión, foros, configuraciones de torneo o páginas de ayuda sin datos de ranking/matchups.
- ❌ **Simulaciones interactivas masivas:** no intentar ejecutar ni scrapear todas las permutaciones del simulador de batalla en vivo; usar únicamente los datos consolidados del ranking y matchups publicados.
- ❌ **Contenido protegido por login o datos de terceros con PII.**
- ❌ **Información ajena a PvP:** estadísticas o recomendaciones exclusivas de incursiones/PvE cuando no aporten a la liga seleccionada.
- ❌ **Inventar disponibilidad o mecánicas:** si una habilidad especial o método de obtención no viene en la fuente oficial, dejarlo explícito como nulo/pendiente de enriquecer (no fabricar datos en el extractor).

---

## 4. Guía de Uso para Agentes y Análisis de Equipos

- **Discovery (`source-scout`):** revisar si `pvpoke.com` expone sus rankings y datos de Pokémon mediante archivos estáticos JSON/endpoints públicos (ej. datos de gamemaster/rankings) antes de recurrir a scraping DOM con Obscura.
- **Límite y liga:** parametrizar `league` y `limit: 200` en la configuración de la ingesta para poder rotar de liga sin tocar el código.
- **Cruce determinista (`dbt`):** cruzar el Top 200 de `pvpoke.com` contra la BD del usuario usando `species_id` + `is_shadow` y comparando `legacy_moves` para identificar:
  1. Pokémon listos para usar (coincidencia exacta incluyendo legacy).
  2. Pokémon poseídos que requieren ajuste de movimientos (indicar alternativa no legacy si falta Elite TM).
  3. Pokémon faltantes del meta (generar ficha de búsqueda con pre-evolución, IVs, nivel y dónde conseguirlos).
- **Recomendación estratégica (capa de consumo / agente):**
  - Construir equipos de 3 Pokémon equilibrando **debilidades, resistencias y cobertura**.
  - Definir rol de cada miembro (*lead*, *safe swap*, *closer*).
  - Describir planes de cambio según el tipo del líder contrincante (ej. si el *lead* es débil frente al rival, indicar qué cambio hacer y por qué).
