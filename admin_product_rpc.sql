-- 검토용: 관리자가 스키마와 권한을 확인한 후 별도로 적용합니다.
-- 상품과 대표 이미지는 하나의 함수 호출(트랜잭션)에서 함께 저장됩니다.
BEGIN;

CREATE FUNCTION public.save_admin_product(
    p_product_id uuid,
    p_create boolean,
    p_category_id bigint,
    p_name text,
    p_description text,
    p_price numeric,
    p_sale_price numeric,
    p_thumbnail_url text,
    p_is_featured boolean
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $function$
DECLARE
    v_image_id uuid;
    v_count integer;
BEGIN
    IF p_product_id IS NULL OR p_create IS NULL OR p_is_featured IS NULL
       OR p_category_id IS NULL OR p_name IS NULL
       OR pg_catalog.length(pg_catalog.btrim(p_name)) NOT BETWEEN 1 AND 200
       OR pg_catalog.length(p_description) > 5000
       OR pg_catalog.length(p_thumbnail_url) > 2048
       OR p_price IS NULL OR p_price::text IN ('NaN', 'Infinity', '-Infinity')
       OR p_price <= 0
       OR (p_sale_price IS NOT NULL AND (
           p_sale_price::text IN ('NaN', 'Infinity', '-Infinity')
           OR p_sale_price < 0 OR p_sale_price > p_price
       ))
       OR NOT EXISTS (SELECT 1 FROM public.categories WHERE id = p_category_id) THEN
        RAISE EXCEPTION '상품 정보가 올바르지 않습니다.';
    END IF;

    IF p_create THEN
        INSERT INTO public.products
            (id, category_id, name, description, price, sale_price, thumbnail_url, is_featured, is_active)
        VALUES
            (p_product_id, p_category_id, p_name, p_description, p_price, p_sale_price,
             p_thumbnail_url, p_is_featured, true);
    ELSE
        -- 같은 상품의 이 함수를 통한 수정은 직렬화됩니다.
        PERFORM id FROM public.products WHERE id = p_product_id FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION '상품을 찾을 수 없습니다.';
        END IF;
        UPDATE public.products
        SET category_id = p_category_id, name = p_name, description = p_description,
            price = p_price, sale_price = p_sale_price, thumbnail_url = p_thumbnail_url,
            is_featured = p_is_featured, updated_at = pg_catalog.now()
        WHERE id = p_product_id;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        IF v_count <> 1 THEN
            RAISE EXCEPTION '상품을 저장하지 못했습니다.';
        END IF;
    END IF;

    SELECT id INTO v_image_id
    FROM public.product_images
    WHERE product_id = p_product_id AND is_representative = true
    ORDER BY created_at, id
    LIMIT 1
    FOR UPDATE;

    UPDATE public.product_images
    SET is_representative = false
    WHERE product_id = p_product_id AND is_representative = true
      AND (p_thumbnail_url IS NULL OR id IS DISTINCT FROM v_image_id);

    IF p_thumbnail_url IS NOT NULL THEN
        IF v_image_id IS NULL THEN
            INSERT INTO public.product_images (product_id, image_url, is_representative, sort_order)
            VALUES (p_product_id, p_thumbnail_url, true, 0);
        ELSE
            UPDATE public.product_images SET image_url = p_thumbnail_url, is_representative = true
            WHERE id = v_image_id AND product_id = p_product_id;
            GET DIAGNOSTICS v_count = ROW_COUNT;
            IF v_count <> 1 THEN
                RAISE EXCEPTION '대표 이미지를 저장하지 못했습니다.';
            END IF;
        END IF;
    END IF;

    RETURN pg_catalog.jsonb_build_object('id', p_product_id);
END;
$function$;

REVOKE ALL ON FUNCTION public.save_admin_product(uuid, boolean, bigint, text, text, numeric, numeric, text, boolean)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.save_admin_product(uuid, boolean, bigint, text, text, numeric, numeric, text, boolean)
    TO service_role;

DO $check$
BEGIN
    IF pg_catalog.has_function_privilege('anon', 'public.save_admin_product(uuid,boolean,bigint,text,text,numeric,numeric,text,boolean)', 'EXECUTE')
       OR pg_catalog.has_function_privilege('authenticated', 'public.save_admin_product(uuid,boolean,bigint,text,text,numeric,numeric,text,boolean)', 'EXECUTE') THEN
        RAISE EXCEPTION '상품 관리 RPC에 불필요한 실행 권한이 있습니다.';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_proc AS p
        CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) AS a
        WHERE p.oid = pg_catalog.to_regprocedure('public.save_admin_product(uuid,boolean,bigint,text,text,numeric,numeric,text,boolean)')
          AND a.privilege_type = 'EXECUTE'
          AND a.grantee <> p.proowner
          AND a.grantee <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'service_role')
    ) THEN
        RAISE EXCEPTION '상품 관리 RPC에 예상하지 못한 실행 권한이 있습니다.';
    END IF;
END;
$check$;
COMMIT;
