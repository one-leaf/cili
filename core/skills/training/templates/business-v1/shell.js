/* business-v1 交互：脑图 ↔ 详情双视图、叶子节点顺序导航、ESC 返回。
   详情页由 render_mindmap.py 预渲染，这里只做显隐与导航状态。 */
(function () {
  const data = window.TRAINING_MAP || { leafOrder: [] };
  const leafOrder = Array.isArray(data.leafOrder) ? data.leafOrder : [];
  const pages = Array.from(document.querySelectorAll('.detail-page'));
  let currentLeaf = -1;

  function pageById(id) {
    return pages.find(function (p) { return p.getAttribute('data-id') === id; });
  }

  function showDetail(id) {
    const page = pageById(id);
    if (!page) return;

    const leafIndex = leafOrder.indexOf(id);
    currentLeaf = leafIndex;
    if (leafIndex >= 0) {
      document.getElementById('prevBtn').disabled = leafIndex === 0;
      document.getElementById('nextBtn').disabled = leafIndex === leafOrder.length - 1;
      document.getElementById('navIndex').textContent = (leafIndex + 1) + ' / ' + leafOrder.length;
    } else {
      document.getElementById('prevBtn').disabled = true;
      document.getElementById('nextBtn').disabled = true;
      document.getElementById('navIndex').textContent = '总览';
    }

    pages.forEach(function (p) { p.classList.toggle('active', p === page); });
    document.getElementById('crumbPath').textContent = page.getAttribute('data-crumb') || '';
    document.getElementById('detailBody').scrollTop = 0;

    document.getElementById('mapView').classList.add('hidden');
    document.getElementById('detailView').classList.add('active');
  }

  function navDetail(dir) {
    const next = currentLeaf + dir;
    if (next >= 0 && next < leafOrder.length) showDetail(leafOrder[next]);
  }

  function goBack() {
    document.getElementById('detailView').classList.remove('active');
    document.getElementById('mapView').classList.remove('hidden');
  }

  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') goBack();
  });

  window.showDetail = showDetail;
  window.navDetail = navDetail;
  window.goBack = goBack;
  window.TRAINING_READY = true;
})();
