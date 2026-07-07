-- ============================================================================
--  TX to PNG Converter -- installer
--  Runs automatically once the .mzp package has copied its files.
--  Registers a macroScript that launches tx_to_png_converter4.py (which in
--  turn calls the bundled oiiotool.exe, auto-discovered next to the script),
--  and adds a persistent "TX to PNG Tools" menu so there's nothing else to
--  configure on the new machine.
-- ============================================================================

global TxToPngConverter_ScriptPath = (getDir #userScripts) + "\\TxToPngConverter\\tx_to_png_converter4.py"

macroScript TxToPngConverter
	category:"ClownTools"
	toolTip:"Convert scene .tx textures to PNG (via oiiotool)"
	buttonText:"TX\u2192PNG"
(
	on execute do
	(
		if (doesFileExist TxToPngConverter_ScriptPath) then
		(
			python.ExecuteFile TxToPngConverter_ScriptPath
		)
		else
		(
			messageBox
				("Could not find:\n" + TxToPngConverter_ScriptPath + \
				 "\n\nPlease re-run the TX to PNG Converter installer.")
				title:"TX to PNG Converter"
		)
	)
)

-- ── Add a persistent menu entry so the tool is one click away, no manual
--    Customize UI step required on the new machine ────────────────────────
try
(
	local menuName = "TX to PNG Tools"
	local mainMenuBar = menuMan.getMainMenuBar()

	-- Remove a previous copy of the menu first, so re-running the
	-- installer (e.g. on update) doesn't create duplicate entries.
	local existingIdx = undefined
	for i = 1 to mainMenuBar.numItems() do
	(
		local it = mainMenuBar.getItem i
		if (it.getTitle() == menuName) do existingIdx = i
	)
	if (existingIdx != undefined) do mainMenuBar.removeItem existingIdx

	local subMenu = menuMan.createMenu menuName
	local action = menuMan.createActionItem "TxToPngConverter" "TX to PNG Tools"
	if (action != undefined) do subMenu.addItem action -1

	local subMenuItem = menuMan.createSubMenuItem menuName subMenu
	mainMenuBar.addItem subMenuItem -1

	menuMan.updateMenuBar()
	-- Persist across restarts
	menuMan.saveMenuFile (menuMan.getDir #menus + "\\DefaultUI.mnu")
)
catch
(
	format "TX to PNG Converter: menu setup skipped (%)\n" (getCurrentException())
)

messageBox
	("TX to PNG Converter installed.\n\n" + \
	 "Find it under the \"TX to PNG Tools\" menu in the main menu bar,\n" + \
	 "or add its button to a toolbar via Customize > Customize User\n" + \
	 "Interface > category \"TX to PNG Tools\".\n\n" + \
	 "oiiotool.exe is bundled and auto-detected -- no extra setup needed.")
	title:"TX to PNG Converter -- Installed"
