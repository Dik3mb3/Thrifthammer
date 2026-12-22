/* Gift guide: filter by game, army and budget, sort the rows, and open the longer lists. */
(function () {
  var root = document.querySelector('.gg');
  var bar = root && root.querySelector('[data-gg-filters]');
  if (!bar) { return; }

  var GAME_ORDER = ['40k', 'aos', 'tow', 'hh', 'kt', 'me', 'necro', 'bb', 'terrain', 'hobby', 'printing', 'cases', 'books', 'video'];
  var BUDGETS = [['', 'Any Budget'], ['0-25', 'Under $25'], ['25-50', '$25 to $50'], ['50-100', '$50 to $100'], ['100-', '$100 and Up']];
  var SORTS = [['', 'Most $ Saved'], ['off', 'Most % Off'], ['price', 'Lowest Price']];

  var rows = Array.prototype.slice.call(root.querySelectorAll('li.gg-row'));
  var sections = Array.prototype.slice.call(root.querySelectorAll('.gg-section'));
  rows.forEach(function (row, index) { row.ggOrder = index; });

  function make(tag, className, text) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    if (text) { node.textContent = text; }
    return node;
  }

  function addOption(parent, value, text) {
    var option = make('option', '', text);
    option.value = value;
    parent.appendChild(option);
  }

  function addSelect(label, options) {
    var wrap = make('label', 'gg-field', label);
    var select = make('select');
    options.forEach(function (pair) { addOption(select, pair[0], pair[1]); });
    wrap.appendChild(select);
    bar.appendChild(wrap);
    select.addEventListener('change', apply);
    return select;
  }

  /* {game key: {label, armies: {army key: name}}} built from the rows on the page. */
  function collectGames() {
    var games = {};
    rows.forEach(function (row) {
      var key = row.getAttribute('data-gg-game');
      if (!games[key]) { games[key] = { label: row.getAttribute('data-gg-game-label'), armies: {} }; }
      var army = row.getAttribute('data-gg-army');
      if (army) { games[key].armies[army] = row.getAttribute('data-gg-army-label'); }
    });
    return games;
  }

  var games = collectGames();
  var order = GAME_ORDER.filter(function (key) { return games[key]; });

  bar.classList.add('gg-filterbar');
  bar.appendChild(make('p', 'gg-filter-title', 'Narrow it down'));
  var gameSelect = addSelect('Game', [['', 'Any Game']].concat(order.map(function (key) { return [key, games[key].label]; })));
  var armySelect = addSelect('Army', []);
  var budgetSelect = addSelect('Budget', BUDGETS);
  var sortSelect = addSelect('Sort', SORTS);

  var status = make('div', 'gg-status');
  var count = make('span', 'gg-count');
  var clear = make('button', 'gg-button', 'Clear Filters');
  count.setAttribute('aria-live', 'polite');
  clear.type = 'button';
  status.appendChild(count);
  status.appendChild(clear);
  bar.appendChild(status);

  /* The Army list follows the Game choice; with no game it is grouped by game. */
  function fillArmies() {
    var chosen = armySelect.value;
    armySelect.textContent = '';
    addOption(armySelect, '', 'Any Army');
    var keys = gameSelect.value ? [gameSelect.value] : order;
    keys.forEach(function (key) {
      var armies = games[key].armies;
      var names = Object.keys(armies).sort(function (a, b) { return armies[a].localeCompare(armies[b]); });
      if (!names.length) { return; }
      var parent = armySelect;
      if (!gameSelect.value) {
        parent = make('optgroup');
        parent.label = games[key].label;
        armySelect.appendChild(parent);
      }
      names.forEach(function (army) { addOption(parent, key + '|' + army, armies[army]); });
    });
    armySelect.value = chosen;
    if (armySelect.selectedIndex < 0) { armySelect.value = ''; }
    armySelect.disabled = armySelect.options.length < 2;
  }

  function matches(row) {
    var game = row.getAttribute('data-gg-game');
    if (gameSelect.value && game !== gameSelect.value) { return false; }
    if (armySelect.value && armySelect.value !== game + '|' + row.getAttribute('data-gg-army')) { return false; }
    if (!budgetSelect.value) { return true; }
    var price = parseFloat(row.getAttribute('data-gg-price'));
    var range = budgetSelect.value.split('-');
    return price >= parseFloat(range[0]) && (!range[1] || price < parseFloat(range[1]));
  }

  function sortValue(row) {
    if (sortSelect.value === 'price') { return parseFloat(row.getAttribute('data-gg-price')) || Infinity; }
    if (sortSelect.value === 'off') { return -(parseFloat(row.getAttribute('data-gg-off')) || 0); }
    return row.ggOrder;
  }

  function sortRows(list) {
    Array.prototype.slice.call(list.children)
      .sort(function (a, b) { return sortValue(a) - sortValue(b) || a.ggOrder - b.ggOrder; })
      .forEach(function (row) { list.appendChild(row); });
  }

  function apply() {
    fillArmies();
    var filtering = !!(gameSelect.value || armySelect.value || budgetSelect.value);
    var total = 0;
    root.classList.toggle('gg-filtering', filtering || !!sortSelect.value);
    sections.forEach(function (section) {
      var sectionRows = section.querySelectorAll('li.gg-row');
      var shown = 0;
      Array.prototype.forEach.call(sectionRows, function (row) {
        row.hidden = filtering && !matches(row);
        if (!row.hidden) { shown += 1; }
      });
      Array.prototype.forEach.call(section.querySelectorAll('.gg-list'), sortRows);
      section.hidden = filtering && sectionRows.length > 0 && !shown;
      if (sectionRows.length) { total += shown; }
    });
    Array.prototype.forEach.call(root.querySelectorAll('.gg-toc a'), function (link) {
      var target = document.getElementById(link.getAttribute('href').slice(1));
      var number = link.parentNode.querySelector('.gg-toc-count');
      link.parentNode.hidden = !!(target && target.hidden);
      if (number) { number.textContent = target.querySelectorAll('li.gg-row:not([hidden])').length; }
    });
    status.hidden = !(filtering || sortSelect.value);
    count.textContent = total === 1 ? '1 gift' : total + ' gifts';
    if (filtering && !total) { count.textContent = 'Nothing matches those filters.'; }
  }

  clear.addEventListener('click', function () {
    gameSelect.value = armySelect.value = budgetSelect.value = sortSelect.value = '';
    apply();
  });

  /* Long sections start short; one button opens the rest. */
  sections.forEach(function (section) {
    var extra = section.querySelectorAll('li.gg-more').length;
    if (!extra) { return; }
    var all = section.querySelectorAll('li.gg-row').length;
    var button = make('button', 'gg-button gg-more-button', 'Show All ' + all);
    button.type = 'button';
    button.setAttribute('aria-expanded', 'false');
    button.addEventListener('click', function () {
      var open = section.classList.toggle('gg-open');
      button.setAttribute('aria-expanded', String(open));
      button.textContent = open ? 'Show Fewer' : 'Show All ' + all;
      if (!open) { section.scrollIntoView(); }
    });
    section.appendChild(button);
  });

  root.classList.add('gg-js');
  apply();
}());
