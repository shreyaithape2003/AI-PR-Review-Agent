"""Simple browser UI for the local review workflow."""

LOCAL_HTML = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>AI PR Review Agent</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }
    form { display: flex; gap: .5rem; margin-bottom: 1rem; }
    input { flex: 1; padding: .6rem; }
    button { padding: .6rem 1rem; }
    #status { padding: .75rem; background: #f3f4f6; }
    table { width: 100%; border-collapse: collapse; margin-top: 1rem; }
    th, td { border: 1px solid #d1d5db; padding: .5rem; text-align: left; vertical-align: top; }
    .PASS { color: #047857; } .FAIL { color: #b91c1c; } .BLOCKED { color: #b45309; }
  </style>
</head>
<body>
  <h1>AI PR Review Agent</h1>
  <form id="review-form">
    <input id="repo" name="repo" placeholder="owner/repository" required>
    <button type="submit">Start review</button>
  </form>
  <div id="status" role="status">Enter a GitHub repository to begin.</div>
  <table>
    <thead><tr><th>PR</th><th>Title</th><th>Verdict</th><th>Checks</th><th>Summary</th></tr></thead>
    <tbody id="results"></tbody>
  </table>
  <script>
    const form = document.getElementById("review-form");
    const status = document.getElementById("status");
    const results = document.getElementById("results");
    let timer;

    function render(data) {
      status.textContent = data.progress || data.status;
      results.replaceChildren();
      if (!(data.results || []).length && data.status === "running") {
        const row = document.createElement("tr");
        const cell = document.createElement("td");
        cell.colSpan = 5;
        cell.textContent = "Review in progress. Results will appear when this PR finishes.";
        row.appendChild(cell);
        results.appendChild(row);
      }
      for (const item of data.results || []) {
        const row = document.createElement("tr");
        const values = [
          `#${item.number}`, item.title, item.verdict, item.checked, item.note
        ];
        values.forEach((value, index) => {
          const cell = document.createElement("td");
          cell.textContent = value;
          if (index === 2) cell.className = item.verdict;
          row.appendChild(cell);
        });
        results.appendChild(row);
      }
    }

    form.addEventListener("submit", async event => {
      event.preventDefault();
      clearInterval(timer);
      status.textContent = "Starting...";
      const response = await fetch("/local/reviews", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({repo: document.getElementById("repo").value})
      });
      const data = await response.json();
      if (!response.ok) {
        status.textContent = data.detail || "Could not start review.";
        return;
      }
      const poll = async () => {
        const current = await fetch(`/local/reviews/${data.review_id}`);
        const state = await current.json();
        render(state);
        if (state.status === "completed" || state.status === "error") {
          clearInterval(timer);
          if (state.error) status.textContent = `${state.progress} ${state.error}`;
        }
      };
      await poll();
      timer = setInterval(poll, 1000);
    });
  </script>
</body>
</html>
"""
