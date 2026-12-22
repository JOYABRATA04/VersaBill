/* Minty UI Kit — page-aware behaviours and charts.
 * The page is selected with <body data-page="...">.
 */
(() => {
  'use strict';
  const page = document.body.dataset.page;
  const $ = selector => document.querySelector(selector);
  const chartInstances = new Map();

  const chartDefaults = {
    responsive: true,
    maintainAspectRatio: false,
    interaction: { intersect: false, mode: 'index' },
    plugins: {
      legend: { display: false },
      tooltip: {
        backgroundColor: '#18392f',
        titleFont: { family: 'Manrope', size: 11, weight: '700' },
        bodyFont: { family: 'DM Sans', size: 10 },
        padding: 11,
        displayColors: false,
        cornerRadius: 9
      }
    },
    scales: {
      x: { grid: { display: false }, border: { display: false }, ticks: { color: '#96a198', font: { family: 'DM Sans', size: 9 } } },
      y: { grid: { color: '#edf1ec', drawTicks: false }, border: { display: false }, ticks: { color: '#96a198', font: { family: 'DM Sans', size: 9 }, callback: value => `₹${Number(value).toLocaleString('en-IN')}` } }
    }
  };

  // Reports: render only server-provided values, never demo revenue.
  if (page === 'reports') {
    const source = $('#live-report-chart-data');
    let series = [];
    try {
      series = source ? JSON.parse(source.textContent) : [];
    } catch (error) {
      console.error('Invalid report chart data.', error);
    }

    document.querySelectorAll('[data-live-report-chart]').forEach((canvas, index) => {
      const row = series[index];
      const fallback = canvas.parentElement.nextElementSibling;
      if (!row || !window.Chart) {
        canvas.hidden = true;
        if (fallback?.hasAttribute('data-report-chart-fallback')) fallback.hidden = false;
        return;
      }
      try {
        const money = new Intl.NumberFormat('en-IN', {
          style: 'currency', currency: row.currency, maximumFractionDigits: 0
        });
        const exactMoney = new Intl.NumberFormat('en-IN', {
          style: 'currency', currency: row.currency, minimumFractionDigits: 2,
          maximumFractionDigits: 2
        });
        const key = `reports-${index}`;
        chartInstances.get(key)?.destroy();
        const chart = new Chart(canvas, {
          type: 'bar',
          data: {
            labels: row.labels,
            datasets: [{
              label: 'Revenue', data: row.values.map(Number),
              backgroundColor: '#315b49', borderRadius: 7, maxBarThickness: 34
            }]
          },
          options: {
            ...chartDefaults,
            scales: {
              ...chartDefaults.scales,
              y: {
                ...chartDefaults.scales.y,
                beginAtZero: true,
                ticks: { ...chartDefaults.scales.y.ticks, callback: value => money.format(value) }
              }
            },
            plugins: {
              ...chartDefaults.plugins,
              tooltip: {
                ...chartDefaults.plugins.tooltip,
                callbacks: { label: context => ` ${exactMoney.format(context.raw)}` }
              }
            }
          }
        });
        chartInstances.set(key, chart);
      } catch (error) {
        console.error('Unable to display report chart.', error);
        canvas.hidden = true;
        if (fallback?.hasAttribute('data-report-chart-fallback')) fallback.hidden = false;
      }
    });
  }

})();
