(() => {
  const path = '/v1/module-results/survey_view';
  window.EarWebModules.register('survey-view', {
    allows: (method, url) => method === 'GET' && url === path,
    async mount(ctx) {
      const {items} = await ctx.request(path);
      ctx.reader.replaceChildren(ctx.el('p', 'survey-scores', items.map(x => x.payload.score).join(',')));
    }
  });
})();
