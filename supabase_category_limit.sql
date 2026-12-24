-- Limite de gasto por mês em cada categoria, em centavos (vazio = sem limite). O da principal vale para a soma
-- das subcategorias. Só acrescenta um campo vazio: nenhum dado existente muda. Rode uma vez no SQL Editor do Supabase.
ALTER TABLE public.categories ADD COLUMN IF NOT EXISTS monthly_limit_cents BIGINT
    CHECK (monthly_limit_cents IS NULL OR monthly_limit_cents > 0);
