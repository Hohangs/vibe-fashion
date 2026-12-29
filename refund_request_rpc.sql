-- 검토용: 실습 DB에 관리자가 별도로 적용하기 전에는 실행되지 않습니다.
-- 기존 테이블과 RLS를 변경하지 않으며 실제 결제 취소나 환불을 수행하지 않습니다.
BEGIN;

CREATE FUNCTION public.submit_refund_request(
    p_order_id uuid,
    p_profile_id uuid,
    p_refund_id uuid
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = ''
AS $function$
DECLARE
    v_order public.orders%ROWTYPE;
    v_refund public.refunds%ROWTYPE;
    v_amount numeric;
    v_count integer;
BEGIN
    -- 같은 주문의 신청을 직렬화한 뒤 관련 신청 행도 잠급니다.
    SELECT * INTO v_order
    FROM public.orders
    WHERE id = p_order_id
    FOR UPDATE;

    IF NOT FOUND OR v_order.profile_id IS DISTINCT FROM p_profile_id
       OR v_order.status <> 'delivered' THEN
        RAISE EXCEPTION '주문을 처리할 수 없습니다.';
    END IF;

    PERFORM r.id FROM public.refunds AS r
    WHERE r.order_id = p_order_id
    ORDER BY r.id
    FOR UPDATE;

    SELECT * INTO v_refund
    FROM public.refunds
    WHERE id = p_refund_id AND order_id = p_order_id AND profile_id = p_profile_id;

    IF NOT FOUND OR v_refund.status <> 'requested'
       OR v_refund.profile_id IS DISTINCT FROM v_order.profile_id THEN
        RAISE EXCEPTION '신청 정보를 확인할 수 없습니다.';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.refunds AS r
        WHERE r.order_id = p_order_id AND r.id <> p_refund_id
    ) THEN
        RAISE EXCEPTION '기존 환불 신청이 있습니다.';
    END IF;
    IF v_refund.category NOT IN ('단순변심', '상품불량', '배송오류', '사이즈불일치', '기타')
       OR pg_catalog.length(pg_catalog.btrim(v_refund.reason)) NOT BETWEEN 1 AND 1000 THEN
        RAISE EXCEPTION '신청 사유가 올바르지 않습니다.';
    END IF;
    IF v_order.total_amount::text IN ('NaN', 'Infinity', '-Infinity')
       OR v_order.shipping_fee::text IN ('NaN', 'Infinity', '-Infinity')
       OR v_order.total_amount < 0 OR v_order.shipping_fee < 0
       OR v_order.shipping_fee > v_order.total_amount THEN
        RAISE EXCEPTION '주문 금액이 올바르지 않습니다.';
    END IF;

    v_amount := v_order.total_amount - v_order.shipping_fee;
    IF v_refund.category IN ('상품불량', '배송오류') THEN
        v_amount := v_amount + v_order.shipping_fee;
    END IF;
    IF v_refund.amount <> 0 AND v_refund.amount <> v_amount THEN
        RAISE EXCEPTION '기존 신청 금액을 확인해야 합니다.';
    END IF;

    UPDATE public.refunds
    SET amount = v_amount, updated_at = pg_catalog.now()
    WHERE id = p_refund_id AND order_id = p_order_id
      AND profile_id = p_profile_id AND status = 'requested';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    IF v_count <> 1 THEN
        RAISE EXCEPTION '신청 금액을 저장하지 못했습니다.';
    END IF;

    UPDATE public.orders
    SET status = 'refund_requested', updated_at = pg_catalog.now()
    WHERE id = p_order_id AND profile_id = p_profile_id AND status = 'delivered';
    GET DIAGNOSTICS v_count = ROW_COUNT;
    IF v_count <> 1 THEN
        RAISE EXCEPTION '주문 상태를 저장하지 못했습니다.';
    END IF;

    RETURN pg_catalog.jsonb_build_object(
        'order_id', p_order_id, 'refund_id', p_refund_id,
        'status', 'refund_requested', 'amount', v_amount::text
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.submit_refund_request(uuid, uuid, uuid)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.submit_refund_request(uuid, uuid, uuid) TO service_role;

-- 변경된 기본 권한으로 다른 역할에 실행 권한이 생겼다면 전체 설치를 중단합니다.
DO $check$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM pg_catalog.pg_proc AS p
        CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) AS a
        WHERE p.oid = pg_catalog.to_regprocedure('public.submit_refund_request(uuid,uuid,uuid)')
          AND a.privilege_type = 'EXECUTE'
          AND a.grantee <> p.proowner
          AND a.grantee <> (SELECT oid FROM pg_catalog.pg_roles WHERE rolname = 'service_role')
    ) THEN
        RAISE EXCEPTION '예상하지 못한 함수 실행 권한이 있습니다.';
    END IF;
END;
$check$;

COMMIT;
