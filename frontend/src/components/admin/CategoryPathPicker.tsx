import { type CategoryTreeNode, useCategoryTree } from '../../api/categories'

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

/**
 * Category picker that goes down the tree one level at a time: main
 * category, then a list of only its subcategories, and so on (the shop
 * has up to 5 levels). The old single <select> listed all ~400 categories
 * flat and unordered, so a subcategory was practically impossible to find
 * (several have the same name under different parents, e.g. "Химикалки").
 *
 * `value` is the deepest chosen category id ('' for none); picking the
 * blank option on a level stops at the level above it.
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
