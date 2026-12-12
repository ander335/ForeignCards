# Coding Guidelines

## Core Principles
- **Strict Validation & Fail Fast**: Never use fallback or default values (e.g., `??`, `||`, `.get(key, default)`) to mask missing required data or invalid states. Throw an exception immediately.
- **No Sentinel or Placeholder Values**: Never invent dummy, sentinel, or placeholder values (e.g., arbitrary timestamps like `12/31 23:59:59`) just to populate a field or satisfy non-nullability. If a value does not naturally exist, make the field optional/nullable instead.
- **Boundary Validation**: Validate payloads, arrays, and types directly at system entry points.
- **No Backward Compatibility Shims**: Do not retain deprecated APIs, route aliases, or legacy wrappers. Update clients and servers in tandem.
- **Dense Code & Vertical Economy**: Write dense, compact code optimizing the number of lines for human reading convenience. Keep simple guards, error raises, and early returns on a single line (`if cond: raise ...`, `if (!cond) throw ...`). Eliminate blank lines between tightly coupled statements so complete logic blocks are viewable at a glance.

## Example (Fail Fast vs Fallback)
```typescript
// TypeScript: throw immediately (never: payload.id ?? '')
if (!payload.id) throw new Error('Missing required id');
```
```python
# Python: raise immediately (never: data.get('id', ''))
if 'id' not in data or data['id'] is None: raise ValueError('Missing required id')
```
