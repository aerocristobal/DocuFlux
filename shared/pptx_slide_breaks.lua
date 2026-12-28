-- Pandoc 3 keeps the text before a table or picture on the same slide ("Content with
-- Caption"), so long documents overflow. Pandoc 2.9 gave each its own slide; insert
-- the breaks that do the same. A heading that starts the slide stays with its table.

-- Same rule as Pandoc: the highest heading level that is followed by content.
local function slide_level(blocks)
  local level = 6
  for i = 1, #blocks - 1 do
    local block, after = blocks[i], blocks[i + 1]
    if block.t == 'Header' and block.level < level
        and after.t ~= 'Header' and after.t ~= 'HorizontalRule' then
      level = block.level
    end
  end
  return level
end

local function starts_with_image(block)
  if block.t ~= 'Para' and block.t ~= 'Plain' then return false end
  local first = block.content[1]
  if first and first.t == 'Link' then first = first.content[1] end
  return first ~= nil and first.t == 'Image'
end

function Pandoc(doc)
  local level = slide_level(doc.blocks)
  local blocks = {}
  local break_after = false
  for _, block in ipairs(doc.blocks) do
    -- Speaker notes stay with the slide they follow.
    if break_after and not (block.t == 'Div' and block.classes:includes('notes')) then
      table.insert(blocks, pandoc.HorizontalRule())
      break_after = false
    end
    -- Pandoc's slide splitter does not see a picture inside a Figure at all.
    local figure = block.t == 'Figure' and #block.content == 1
        and starts_with_image(block.content[1])
    if figure or block.t == 'Table' or starts_with_image(block) then
      local previous = blocks[#blocks]
      if not (previous and previous.t == 'Header' and previous.level == level) then
        table.insert(blocks, pandoc.HorizontalRule())
      end
    end
    table.insert(blocks, block)
    break_after = break_after or figure
  end
  doc.blocks = blocks
  return doc
end
