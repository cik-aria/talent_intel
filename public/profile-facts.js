/* Shared date-only profile facts. Derivation never changes the PocketBase record. */
(function () {
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June',
    'July', 'August', 'September', 'October', 'November', 'December'];

  function calendarDate(value) {
    if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
    const [year, month, day] = value.split('-').map(Number);
    const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
    const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    return year > 0 && month >= 1 && month <= 12 && day >= 1 && day <= days[month - 1]
      ? {iso: value, year, month, day} : null;
  }

  function todayDate(value) {
    if (value !== undefined) return calendarDate(value);
    const parts = new Intl.DateTimeFormat('en', {timeZone: 'Asia/Kuala_Lumpur',
      year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date());
    const by = Object.fromEntries(parts.map(part => [part.type, part.value]));
    return calendarDate(`${by.year}-${by.month}-${by.day}`);
  }

  function birthDate(value, today) {
    const parsed = calendarDate(value);
    return parsed && today && parsed.iso <= today.iso ? parsed : null;
  }

  function talentBirthDate(value, today) {
    const parsed = birthDate(value, todayDate(today));
    return parsed ? {iso: parsed.iso, label: `${parsed.day} ${MONTHS[parsed.month - 1]} ${parsed.year}`} : null;
  }

  function talentAge(person, today) {
    if (!person || typeof person !== 'object') return null;
    const current = todayDate(today);
    if (!current) return null;
    const born = birthDate(person.date_of_birth, current);
    if (born) {
      const birthdayPending = current.month < born.month ||
        (current.month === born.month && current.day < born.day);
      return current.year - born.year - (birthdayPending ? 1 : 0);
    }
    if (!['number', 'string'].includes(typeof person.estimated_age)) return null;
    const age = Number(person.estimated_age);
    if (!Number.isInteger(age) || age <= 0) return null;
    const validYear = ['number', 'string'].includes(typeof person.age_valid_year)
      ? Number(person.age_valid_year) : 0;
    return Number.isInteger(validYear) && validYear > 0 && validYear < current.year
      ? age + current.year - validYear : age;
  }

  function timestamp(value) {
    if (typeof value !== 'string') return null;
    const day = calendarDate(value.slice(0, 10));
    if (!day) return null;
    if (value.length === 10) return Date.parse(value + 'T00:00:00Z');
    // PocketBase uses a space before the time; ISO timestamps use T. A zone
    // is required so the browser's local timezone cannot change freshness.
    if (!/^\d{4}-\d{2}-\d{2}[T ](?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(value)) return null;
    const parsed = Date.parse(value.replace(' ', 'T'));
    return Number.isFinite(parsed) ? parsed : null;
  }

  function talentLatestUpdated(person) {
    if (!person || typeof person !== 'object') return '';
    const values = [timestamp(person.updated), timestamp(person.last_updated)].filter(value => value !== null);
    return values.length ? new Date(Math.max(...values)).toISOString().slice(0, 10) : '';
  }

  Object.assign(globalThis, {talentBirthDate, talentAge, talentLatestUpdated});
})();
