-- Compra no cartão que foi cancelada: quando, e como o banco devolveu o dinheiro ('settled' = as parcelas que faltam
-- param de vir; 'credit' = crédito do valor inteiro e as parcelas seguem). A marca fica em todas as parcelas da compra.
-- Só acrescenta dois campos vazios: nenhum dado existente muda. Rode uma vez no SQL Editor do Supabase.
ALTER TABLE public.transactions
    ADD COLUMN IF NOT EXISTS cancelled_on DATE,
    ADD COLUMN IF NOT EXISTS cancelled_mode TEXT CHECK (cancelled_mode IS NULL OR cancelled_mode IN ('settled', 'credit'));
