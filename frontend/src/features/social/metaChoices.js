// Keep the OAuth asset list scoped to permissions granted at exchange and now.
export function metaChoices(channels, authorized, pages, numbers, requested) {
  const valid = (items) => Array.isArray(items) ? items.filter(item => item?.id) : [];
  const assets = {
    instagram: valid(pages).filter(page => page.instagram_business_account?.id),
    whatsapp: valid(numbers),
    facebook: valid(pages),
  };
  const available = Object.keys(assets).filter(channel =>
    Array.isArray(channels) && channels.includes(channel) &&
    Array.isArray(authorized) && authorized.includes(channel) && assets[channel].length
  );
  const activeTab = available.includes(requested) ? requested : available[0] ?? null;
  return { available, activeTab, displayedAccounts: assets[activeTab] ?? [] };
}
