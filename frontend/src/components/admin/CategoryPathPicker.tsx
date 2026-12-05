import { useMemo, useState } from 'react'
import { type CategoryTreeNode, useCategoryTree } from '../../api/categories'

const MAX_RESULTS = 30

/** The chain of nodes from a top-level category down to `id`, or [] when
 * `id` is empty or not in the tree. */
function pathTo(nodes: CategoryTreeNode[], id: string): CategoryTreeNode[] {
  for (const node of nodes) {
    if (node.id === id) return [node]
    const below = pathTo(node.children ?? [], id)
    if (below.length) return [node, ...below]
  }
  return []
}

/** Every category with the names of its parents, for the search box. */
function flatten(
  nodes: CategoryTreeNode[],
  parents: string[] = [],
): { id: string; name: string; path: string[] }[] {
  return nodes.flatMap((node) => [
    { id: node.id, name: node.name, path: [...parents, node.name] },
    ...flatten(node.children ?? [], [...parents, node.name]),
  ])
}

/**
 * Category picker that goes down the tree one level at a time: main
 * category, then a list of only its subcategories, and so on (the shop
 * has up to 5 levels). The old single <select> listed all ~400 categories
 * flat and unordered, so a subcategory was practically impossible to find
 * (several have the same name under different parents, e.g. "Химикалки").
 *
 * `value` is the deepest chosen category id ('' for none); picking the
 * blank option on a level stops at the level above it.
 *
 * A search box above the lists finds a category at any depth by part of
 * its name and shows its full path, so the admin doesn't have to know
 * where it lives; picking a result fills the lists below.
 */
export function CategoryPathPicker({
  value,
  onChange,
  emptyLabel = 'Без категория',
}: {
  value: string
  onChange: (id: string) => void
  emptyLabel?: string
}) {
  const { data: tree } = useCategoryTree()
  const [query, setQuery] = useState('')
  const all = useMemo(() => (tree ? flatten(tree) : []), [tree])
  const needle = query.trim().toLocaleLowerCase('bg')
  const results = needle ? all.filter((c) => c.name.toLocaleLowerCase('bg').includes(needle)) : []

  if (!tree) {
    return <div className="text-sm text-slate-500">Зареждане на категориите…</div>
  }

  const path = pathTo(tree, value)
  // One <select> per level: the top level, plus one more under each chosen
  // category that has subcategories.
  const levels: { options: CategoryTreeNode[]; selected: string; parentId: string }[] = [
    { options: tree, selected: path[0]?.id ?? '', parentId: '' },
  ]
  path.forEach((node) => {
    if (node.children?.length) {
      const next = path[levels.length]
      levels.push({ options: node.children, selected: next?.id ?? '', parentId: node.id })
    }
  })

  return (
    <div className="flex flex-col gap-2">
      <div className="relative">
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            // Enter picks the first match instead of submitting the form.
            if (event.key === 'Enter') {
              event.preventDefault()
              if (results[0]) {
                onChange(results[0].id)
                setQuery('')
              }
            }
          }}
          placeholder="Търси категория…"
          aria-label="Търси категория"
          className="w-full rounded-ui border border-slate-300 px-3 py-2"
        />
        {needle && (
          <ul className="absolute left-0 right-0 top-full z-20 mt-1 max-h-72 overflow-y-auto rounded-ui border border-slate-200 bg-surface py-1 shadow-lg">
            {results.length === 0 && (
              <li className="px-3 py-2 text-sm text-slate-500">Няма такава категория.</li>
            )}
            {results.slice(0, MAX_RESULTS).map((c) => (
              <li key={c.id}>
                <button
                  type="button"
                  onClick={() => {
                    onChange(c.id)
                    setQuery('')
                  }}
                  className="block w-full px-3 py-1.5 text-left text-sm hover:bg-primary/10"
                >
                  <span className="font-medium text-slate-900">{c.name}</span>
                  {c.path.length > 1 && (
                    <span className="block text-xs text-slate-500">
                      {c.path.slice(0, -1).join(' › ')}
                    </span>
                  )}
                </button>
              </li>
            ))}
            {results.length > MAX_RESULTS && (
              <li className="px-3 py-1.5 text-xs text-slate-500">
                Още {results.length - MAX_RESULTS} - уточнете търсенето.
              </li>
            )}
          </ul>
        )}
      </div>
      {path.length > 1 && (
        <p className="text-xs text-slate-500">Избрано: {path.map((n) => n.name).join(' › ')}</p>
      )}
      {levels.map((level, index) => (
        <select
          key={`${index}-${level.parentId}`}
          value={level.selected}
          onChange={(event) => onChange(event.target.value || level.parentId)}
          aria-label={index === 0 ? 'Категория' : `Подкатегория (ниво ${index + 1})`}
          className="rounded-ui border border-slate-300 px-3 py-2"
          style={{ marginLeft: index * 16 }}
        >
          <option value="">
            {index === 0 ? emptyLabel : '— без подкатегория (остава горната) —'}
          </option>
          {level.options.map((node) => (
            <option key={node.id} value={node.id}>
              {node.name}
              {node.children?.length ? ` (${node.children.length})` : ''}
            </option>
          ))}
        </select>
      ))}
    </div>
  )
}
