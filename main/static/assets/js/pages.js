/* VersaBill UI Kit — page-aware behaviours and charts.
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

  const salesSets = {
    7: { labels: ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'], revenue: [28400, 31900, 29600, 38200, 35400, 42600, 48590], orders: [108, 121, 113, 146, 139, 164, 186] },
    30: { labels: ['1–5', '6–10', '11–15', '16–20', '21–25', '26–30'], revenue: [132000, 148000, 141000, 169000, 178000, 194000], orders: [502, 554, 536, 611, 642, 701] },
    90: { labels: ['Aug', 'Sep', 'Oct'], revenue: [428000, 462000, 518000], orders: [1621, 1744, 1912] }
  };

  const buildSalesChart = range => {
    const canvas = $('#salesChart');
    if (!canvas || !window.Chart) return;
    const series = salesSets[range] || salesSets[7];
    const previous = chartInstances.get('sales');
    previous?.destroy();
    const ctx = canvas.getContext('2d');
    const gradient = ctx.createLinearGradient(0, 0, 0, 260);
    gradient.addColorStop(0, 'rgba(49, 91, 73, .20)');
    gradient.addColorStop(1, 'rgba(49, 91, 73, 0)');
    const chart = new Chart(ctx, {
      type: 'line',
      data: { labels: series.labels, datasets: [
        { label: 'Revenue', data: series.revenue, borderColor: '#315b49', backgroundColor: gradient, fill: true, tension: .38, borderWidth: 2.5, pointRadius: 3, pointHoverRadius: 5, pointBackgroundColor: '#d0e875', pointBorderColor: '#315b49', pointBorderWidth: 1.5, yAxisID: 'y' },
        { label: 'Orders', data: series.orders, borderColor: '#d0e875', backgroundColor: 'transparent', fill: false, tension: .38, borderWidth: 2, pointRadius: 2.5, pointHoverRadius: 4, pointBackgroundColor: '#d0e875', yAxisID: 'y1' }
      ] },
      options: {
        ...chartDefaults,
        scales: {
          ...chartDefaults.scales,
          y: { ...chartDefaults.scales.y, beginAtZero: true },
          y1: { display: false, position: 'right', beginAtZero: true, grid: { display: false } }
        }
      }
    });
    chartInstances.set('sales', chart);
  };

  if (page === 'index') {
    buildSalesChart(7);
    window.VersaBill.updateSalesChart = buildSalesChart;
  }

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

  // Page-specific date labels on reports / reservation pages.
  document.querySelectorAll('[data-current-date]').forEach(node => {
    node.textContent = new Intl.DateTimeFormat('en-IN', { day: '2-digit', month: 'short', year: 'numeric' }).format(new Date());
  });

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
