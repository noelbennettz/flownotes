// What opening a closed folder costs now: its rows are built on the first open, and reopening
// after that only flips a class. Reports the element count before/after and both timings.
(async () => {
  const tree = document.querySelector("#tree");
  const before = tree.getElementsByTagName("*").length;
  const closed = [...document.querySelectorAll(".tree-node")].filter(
    (node) => !node.classList.contains("is-open"),
  );
  const firstOpens = [];
  const reopens = [];
  for (const node of closed.slice(0, 5)) {
    let start = performance.now();
    node.firstElementChild.click();
    void document.body.offsetHeight;
    firstOpens.push(performance.now() - start);
    node.firstElementChild.click();
    void document.body.offsetHeight;
    start = performance.now();
    node.firstElementChild.click();
    void document.body.offsetHeight;
    reopens.push(performance.now() - start);
    node.firstElementChild.click();
    void document.body.offsetHeight;
  }
  const median = (values) =>
    values.length ? values.slice().sort((a, b) => a - b)[Math.floor(values.length / 2)] : 0;
  return JSON.stringify({
    elementsBefore: before,
    elementsAfter: tree.getElementsByTagName("*").length,
    noteRows: tree.querySelectorAll(".tree-row--file").length,
    firstOpen: Math.round(median(firstOpens) * 100) / 100,
    reopen: Math.round(median(reopens) * 100) / 100,
  });
})()
